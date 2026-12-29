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


def _run(capsys: pytest.CaptureFixture[str], start: str, end: str) -> str:
    assert list_meetings.main(["--from", start, "--to", end]) == 0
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
            attendees=[{"email": "x@example.com"}],
        ),
    ]

    out = _run(capsys, "2026-12-29", "2026-12-30")

    assert out.index("10:30-11:30｜daily｜會議室(小)(3)預約｜你建立的") < out.index(
        "14:00-15:00｜牙醫"
    )
    assert "10:00-11:00｜別人的｜會議室(小)(3)預約\n" in out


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

    assert "2027-01-01 週五（國定假日 元旦）\n  沒有會議" in out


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
