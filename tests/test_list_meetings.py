"""Tests for the calendar-booking skill's meeting lookup (no network)."""

from __future__ import annotations

import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(
    0, str(Path(__file__).parent.parent / "src/hermes/skill/alice/calendar-booking/scripts")
)
import list_meetings  # noqa: E402
import plan_rooms  # noqa: E402

ME, ROOM = "me@example.com", "s@group.calendar.google.com"


def _event(start: str, end: str, title: str, **extra: object) -> dict:
    return {"summary": title, "start": {"dateTime": start}, "end": {"dateTime": end}, **extra}


@pytest.fixture
def calendars(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict]]:
    events: dict[str, list[dict]] = {}

    def fake(path: str, params: dict, body: dict | None = None) -> dict:
        if path == "/users/me/calendarList":
            return {
                "items": [
                    {"id": ME, "summary": ME, "primary": True},
                    {"id": ROOM, "summary": "會議室(小)(3)預約"},
                    {"id": "s@resource.calendar.google.com", "summary": "會議室(小) (3)"},
                    {"id": plan_rooms.HOLIDAYS_ID, "summary": "台灣的節慶假日"},
                ]
            }
        return {"items": events.get(urllib.parse.unquote(path.split("/")[2]), [])}

    monkeypatch.setattr(plan_rooms, "call_google", fake)
    return events


def _run(capsys: pytest.CaptureFixture[str], start: str, end: str, *more: str) -> str:
    assert list_meetings.main(["--from", start, "--to", end, *more]) == 0
    return capsys.readouterr().out


def test_merges_the_personal_and_room_calendars_in_time_order(
    calendars: dict[str, list[dict]], capsys: pytest.CaptureFixture[str]
) -> None:
    calendars[ME] = [_event("2026-12-29T14:00:00+08:00", "2026-12-29T15:00:00+08:00", "牙醫")]
    calendars[ROOM] = [
        _event("2026-12-29T02:30:00Z", "2026-12-29T03:30:00Z", "daily", creator={"email": ME}),
        _event(
            "2026-12-30T10:00:00+08:00",
            "2026-12-30T11:00:00+08:00",
            "別人的",
            creator={"email": "x@example.com"},
        ),
    ]

    out = _run(capsys, "2026-12-29", "2026-12-30")

    assert out.index("10:30-11:30｜daily｜會議室(小)(3)預約｜你建立的") < out.index(
        "14:00-15:00｜牙醫"
    )


def test_a_room_listing_puts_each_calendar_under_its_own_heading_even_when_empty(
    calendars: dict[str, list[dict]], capsys: pytest.CaptureFixture[str]
) -> None:
    """Mixed into one list, a room's only meeting was overlooked and the room called free."""
    calendars[ROOM] = [
        _event(
            "2026-12-30T10:00:00+08:00",
            "2026-12-30T11:00:00+08:00",
            "別人的",
            creator={"email": "x@example.com"},
        ),
    ]

    out = _run(capsys, "2026-12-29", "2026-12-30", "--scope", "rooms")

    first, second = out.split("2026-12-30 週三")
    assert "【會議室(小)(3)預約】沒有會議" in first
    assert "【個人行事曆】沒有會議" in second
    assert (
        "【會議室(小)(3)預約】\n    10:00-11:00｜別人的｜別人訂的，建立者 x@example.com" in second
    )


def test_other_peoples_meetings_are_left_out_unless_asked_for(
    calendars: dict[str, list[dict]], capsys: pytest.CaptureFixture[str]
) -> None:
    """The default listing once told a user about a colleague's meetings as their own."""
    slot = ("2026-12-29T10:00:00+08:00", "2026-12-29T11:00:00+08:00")
    calendars[ROOM] = [
        _event(*slot, "平台系統會議", creator={"email": "chris@example.com"}),
        _event(*slot, "我訂的", creator={"email": "Me@Example.com"}),
        _event(*slot, "邀請我的", attendees=[{"email": ME}]),
    ]

    out = _run(capsys, "2026-12-29", "2026-12-30")

    assert "平台系統會議" not in out
    assert "｜我訂的｜會議室(小)(3)預約｜你建立的" in out
    assert "｜邀請我的｜會議室(小)(3)預約｜你在名單上" in out
    assert "2026-12-30 週三\n  沒有你的會議" in out


def test_an_invitation_copied_to_the_personal_calendar_is_listed_once_with_its_room(
    calendars: dict[str, list[dict]], capsys: pytest.CaptureFixture[str]
) -> None:
    """The room's copy names only the mailing list, so the personal copy decides."""
    slot = ("2026-12-29T10:00:00+08:00", "2026-12-29T11:00:00+08:00")
    people = [{"email": "rd-team@example.com"}]
    calendars[ROOM] = [_event(*slot, "全組會議", iCalUID="a@google.com", attendees=people)]
    calendars[ME] = [_event(*slot, "全組會議", iCalUID="a@google.com", attendees=people)]

    out = _run(capsys, "2026-12-29", "2026-12-29")

    assert out.count("全組會議") == 1
    assert "｜全組會議｜會議室(小)(3)預約｜你在名單上" in out


def test_says_so_when_a_day_is_empty_or_a_holiday(
    calendars: dict[str, list[dict]], capsys: pytest.CaptureFixture[str]
) -> None:
    calendars[plan_rooms.HOLIDAYS_ID] = [
        {
            "summary": "元旦",
            "description": "國定假日",
            "start": {"date": "2027-01-01"},
            "end": {"date": "2027-01-02"},
        }
    ]

    out = _run(capsys, "2027-01-01", "2027-01-01")

    assert "2027-01-01 週五（國定假日 元旦）\n  沒有你的會議" in out


def test_shows_all_day_and_overnight_events_on_every_day_they_cover(
    calendars: dict[str, list[dict]], capsys: pytest.CaptureFixture[str]
) -> None:
    calendars[ME] = [
        {"summary": "出差", "start": {"date": "2026-12-29"}, "end": {"date": "2026-12-31"}},
        _event("2026-12-29T23:00:00+08:00", "2026-12-30T01:00:00+08:00", "跨夜"),
    ]

    out = _run(capsys, "2026-12-29", "2026-12-30")

    assert out.count("整天｜出差") == 2
    assert out.count("｜跨夜") == 2


def test_a_failed_lookup_is_never_reported_as_no_meetings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_args: object) -> dict:
        raise plan_rooms.PlanError("Google 回應 HTTP 401")

    monkeypatch.setattr(plan_rooms, "call_google", fail)

    assert list_meetings.main(["--from", "2026-12-29", "--to", "2026-12-29"]) == 1
    captured = capsys.readouterr()
    assert "失敗：Google 回應 HTTP 401" in captured.err
    assert "沒有會議" not in captured.out


def test_running_it_leaves_no_bytecode_in_the_skill_folder() -> None:
    assert sys.dont_write_bytecode


def test_asking_about_one_room_lists_only_that_room(
    calendars: dict[str, list[dict]], capsys: pytest.CaptureFixture[str]
) -> None:
    calendars[ME] = [_event("2026-12-29T14:00:00+08:00", "2026-12-29T15:00:00+08:00", "牙醫")]

    out = _run(capsys, "2026-12-29", "2026-12-29", "--scope", "rooms", "--room", "小")

    assert "【會議室(小)(3)預約】沒有會議" in out
    assert "牙醫" not in out
    unknown = ["--from=2026-12-29", "--to=2026-12-29", "--scope=rooms", "--room=地下室"]
    assert list_meetings.main(unknown) == 1
    assert "找不到" in capsys.readouterr().err
