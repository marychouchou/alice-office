"""Tests for the calendar-booking skill's room planner (no network)."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = (
    Path(__file__).parent.parent / "src/hermes/skill/alice/calendar-booking/scripts/plan_rooms.py"
)
SMALL, LARGE = "s@group.calendar.google.com", "l@group.calendar.google.com"
SMALL_ROOM = "s@resource.calendar.google.com"
ARGS = ["--time", "10:30-11:30", "--title", "daily", "--rooms", "小", "大"]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("plan_rooms", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["plan_rooms"] = module
    spec.loader.exec_module(module)
    return module


planner = _load()


def _event(day: str, start: str, end: str, title: str = "other") -> dict:
    return {
        "summary": title,
        "start": {"dateTime": f"{day}T{start}:00+08:00"},
        "end": {"dateTime": f"{day}T{end}:00+08:00"},
    }


@pytest.fixture
def run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Callable[..., tuple[int, str]]:
    """Run the planner for a date range against a fake Google calendar."""

    def _run(
        events: dict[str, list[dict]], start: str, end: str, *extra: str, errors: str = ""
    ) -> tuple[int, str]:
        def fake(path: str, params: dict, body: dict | None = None) -> dict:
            if path == "/users/me/calendarList":
                names = {
                    SMALL: "會議室(小)(3)預約",
                    SMALL_ROOM: "會議室(小) (3)",
                    LARGE: "會議室(大)(10)預約",
                }
                return {"items": [{"id": i, "summary": n} for i, n in names.items()]}
            if path == "/freeBusy":
                assert body is not None
                return {
                    "calendars": {
                        i["id"]: {
                            "busy": [
                                {"start": e["start"]["dateTime"], "end": e["end"]["dateTime"]}
                                for e in events.get(i["id"], [])
                            ],
                            **({"errors": [{"reason": "notFound"}]} if i["id"] == errors else {}),
                        }
                        for i in body["items"]
                    }
                }
            calendar_id = planner.urllib.parse.unquote(path.split("/")[2])
            return {"items": events.get(calendar_id, [])}

        monkeypatch.setattr(planner, "call_google", fake)
        code = planner.main(["--from", start, "--to", end, *ARGS, *extra])
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return _run


def test_picks_the_first_room_that_is_free_that_day(run: Callable[..., tuple[int, str]]) -> None:
    # Half an hour of overlap on Tuesday, and only on the room's resource calendar.
    busy = {SMALL_ROOM: [_event("2027-03-02", "10:00", "11:00")]}

    code, out = run(busy, "2027-03-02", "2027-03-03")

    assert code == 0
    assert "2027-03-02 週二  → 大（小 有衝突）" in out
    assert "2027-03-03 週三  → 小" in out


def test_a_meeting_that_ends_when_ours_starts_is_not_a_clash(
    run: Callable[..., tuple[int, str]],
) -> None:
    busy = {SMALL: [_event("2027-03-02", "09:30", "10:30"), _event("2027-03-02", "11:30", "12:00")]}

    assert "→ 小" in run(busy, "2027-03-02", "2027-03-02")[1]


def test_says_that_nothing_is_booked_yet(run: Callable[..., tuple[int, str]]) -> None:
    out = run({}, "2027-03-05", "2027-03-08")[1]

    assert "還沒有建立任何會議" in out


def test_a_single_saturday_is_planned_but_a_range_skips_it(
    run: Callable[..., tuple[int, str]],
) -> None:
    assert "2027-03-06 週六  → 小" in run({}, "2027-03-06", "2027-03-06")[1]
    assert "2027-03-06" not in run({}, "2027-03-05", "2027-03-08")[1]


def test_skips_public_holidays_but_not_festivals(run: Callable[..., tuple[int, str]]) -> None:
    def entry(day: str, after: str, name: str, kind: str) -> dict:
        return {
            "summary": name,
            "description": kind,
            "start": {"date": day},
            "end": {"date": after},
        }

    events = {
        planner.HOLIDAYS_ID: [
            entry("2027-03-01", "2027-03-02", "和平紀念日補假", "國定假日"),
            entry("2027-03-29", "2027-03-30", "青年節", "假日節慶\n如要隱藏"),
        ]
    }

    out = run(events, "2027-03-01", "2027-03-29")[1]
    assert "2027-03-01 週一  不排，國定假日 和平紀念日補假" in out
    assert "2027-03-29 週一  → 小" in out
    assert (
        "2027-03-01 週一  → 小" in run(events, "2027-03-01", "2027-03-01", "--include-holidays")[1]
    )


def test_a_full_day_is_left_for_the_user(run: Callable[..., tuple[int, str]]) -> None:
    clash = _event("2027-03-02", "10:00", "12:00")

    out = run({SMALL: [clash], LARGE: [clash]}, "2027-03-02", "2027-03-02")[1]

    assert "全滿（小、大 都有衝突）" in out
    assert "create_events" not in out


def test_rerun_after_booking_tells_done_from_wrong(run: Callable[..., tuple[int, str]]) -> None:
    events = {
        SMALL: [
            _event("2027-03-02", "10:30", "11:30", "daily"),
            _event("2027-03-02", "10:00", "11:00", "platform"),
            _event("2027-03-03", "10:30", "11:30", "daily"),
            _event("2027-03-04", "10:30", "11:30", "daily"),
        ],
        LARGE: [_event("2027-03-04", "10:30", "11:30", "daily")],
    }

    out = run(events, "2027-03-02", "2027-03-04")[1]

    assert "2027-03-02 週二  有問題：已在 小，但跟「platform」衝突" in out
    assert "2027-03-03 週三  已經有，在 小" in out
    assert "2027-03-04 週四  有問題：已在 小、大，但建了 2 筆" in out


def test_a_calendar_that_could_not_be_read_is_never_free(
    run: Callable[..., tuple[int, str]],
) -> None:
    code, out = run({}, "2027-03-02", "2027-03-02", errors=SMALL_ROOM)

    assert code == 1
    assert "不能當成有空" in out


def test_an_unknown_room_lists_the_candidates(run: Callable[..., tuple[int, str]]) -> None:
    code, out = run({}, "2027-03-02", "2027-03-02", "--rooms", "特大")

    assert code == 1
    assert "「特大」找不到預約行事曆" in out
    assert "會議室(小)(3)預約" in out


@pytest.mark.parametrize(
    ("title", "start", "end"),
    [("(Daily)", "10:30", "11:30"), ("RD daily", "10:30", "11:30"), ("daily", "11:00", "12:00")],
)
def test_the_same_meeting_under_another_name_or_time_is_not_booked_twice(
    run: Callable[..., tuple[int, str]], title: str, start: str, end: str
) -> None:
    out = run({LARGE: [_event("2027-03-02", start, end, title)]}, "2027-03-02", "2027-03-02")[1]

    assert f"有問題：當天已有 大 {start}-{end}「{title}」" in out
    assert "create_events" not in out


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("明天", "2026-12-30"),
        ("昨天", "2026-12-28"),
        ("後天", "2026-12-31"),
        ("本週五", "2027-01-01"),
        ("這禮拜天", "2027-01-03"),
        ("上週五", "2026-12-25"),
        ("下週三", "2027-01-06"),
        ("下周三", "2027-01-06"),
        ("下個星期三", "2027-01-06"),
        ("下下週一", "2027-01-11"),
        ("2027-03-01", "2027-03-01"),
    ],
)
def test_reads_days_the_way_the_user_says_them(
    monkeypatch: pytest.MonkeyPatch, said: str, expected: str
) -> None:
    monkeypatch.setattr(planner, "today", lambda: date(2026, 12, 29))

    assert planner.parse_day(said) == date.fromisoformat(expected)


def test_an_unclear_day_is_refused_rather_than_guessed(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["--from", "週三", "--to", "週三", "--time", "10:30-11:30", "--title", "x"]

    with pytest.raises(SystemExit):
        planner.main([*argv, "--rooms", "小"])

    assert "看不懂日期「週三」" in capsys.readouterr().err
