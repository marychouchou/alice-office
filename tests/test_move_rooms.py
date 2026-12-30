"""Tests for the calendar-booking skill's one-call room change (no network)."""

from __future__ import annotations

import sys
import urllib.parse
from collections.abc import Callable
from pathlib import Path

import pytest

sys.path.insert(
    0, str(Path(__file__).parent.parent / "src/hermes/skill/alice/calendar-booking/scripts")
)
import move_rooms  # noqa: E402
import plan_rooms  # noqa: E402

ME = "me@example.com"
SMALL, LARGE = "s@group.calendar.google.com", "l@group.calendar.google.com"
Run = Callable[..., tuple[int, str]]


class FakeGoogle:
    """Calendars whose events can be moved."""

    def __init__(self) -> None:
        self.events: dict[str, list[dict]] = {SMALL: [], LARGE: []}
        self.refuse = False

    def add(self, calendar: str, start: str, end: str, title: str, by: str = ME) -> dict:
        event = {
            "id": f"e{sum(map(len, self.events.values()))}",
            "summary": title,
            "creator": {"email": by},
            "start": {"dateTime": f"2027-01-06T{start}:00+08:00"},
            "end": {"dateTime": f"2027-01-06T{end}:00+08:00"},
        }
        self.events[calendar].append(event)
        return event

    def titles(self, calendar: str) -> list[str]:
        return [e["summary"] for e in self.events[calendar]]

    def __call__(self, path: str, params: dict, body: dict | None = None) -> dict:
        if path == "/users/me/calendarList":
            names = {SMALL: "會議室(小)(3)預約", LARGE: "會議室(大)(10)預約"}
            rooms = [{"id": i, "summary": n} for i, n in names.items()]
            return {"items": [{"id": ME, "summary": ME, "primary": True}, *rooms]}
        if path == "/freeBusy":
            assert body is not None
            return {"calendars": {i["id"]: self._busy(i["id"]) for i in body["items"]}}
        parts = [urllib.parse.unquote(p) for p in path.split("/")]
        if parts[-1] != "move":
            return {"items": list(self.events[parts[2]])}
        if self.refuse:
            raise plan_rooms.PlanError("Google 回應 HTTP 403，沒有查到資料，不能當成有空。")
        event = next(e for e in self.events[parts[2]] if e["id"] == parts[4])
        self.events[parts[2]].remove(event)
        self.events[params["destination"]].append(event)
        return event

    def _busy(self, calendar: str) -> dict:
        times = [(e["start"]["dateTime"], e["end"]["dateTime"]) for e in self.events[calendar]]
        return {"busy": [{"start": s, "end": e} for s, e in times]}


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> FakeGoogle:
    fake = FakeGoogle()
    monkeypatch.setattr(plan_rooms, "call_google", fake)
    return fake


@pytest.fixture
def run(google: FakeGoogle, capsys: pytest.CaptureFixture[str]) -> Run:
    def _run(title: str = "daily", to: str = "大", *more: str) -> tuple[int, str]:
        code = move_rooms.main([f"--title={title}", "--day=2027-01-06", f"--to={to}", *more])
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return _run


def test_the_meeting_ends_up_in_the_new_room_only(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "10:30", "11:30", "daily")

    code, out = run()

    assert code == 0
    assert (google.titles(SMALL), google.titles(LARGE)) == ([], ["daily"])
    assert "已移動" in out
    assert "2027-01-06 週三 10:30-11:30｜daily｜會議室(大)(10)預約" in out


def test_a_taken_room_leaves_the_meeting_where_it_was(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "10:30", "11:30", "daily")
    google.add(LARGE, "11:00", "12:00", "董事會", by="x@example.com")

    code, out = run()

    assert code == 1
    assert google.titles(SMALL) == ["daily"]
    assert "已經有人，沒有移動" in out


def test_somebody_elses_meeting_is_not_moved(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "10:30", "11:30", "面試", by="x@example.com")

    code, out = run("面試")

    assert code == 1
    assert google.titles(SMALL) == ["面試"]
    assert "別人訂的，沒有移動" in out


def test_two_matches_are_left_for_the_user_to_choose(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "10:30", "11:30", "daily")
    google.add(SMALL, "15:00", "16:00", "daily")

    code, out = run()
    assert code == 1
    assert "不只一場" in out

    code, _ = run("daily", "大", "--start=15:00")
    assert code == 0
    assert len(google.titles(SMALL)) == len(google.titles(LARGE)) == 1


def test_a_meeting_that_is_not_there_lists_what_is(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "10:30", "11:30", "daily")

    code, out = run("週會")

    assert code == 1
    assert "找不到這場會議。沒有移動任何會議" in out
    assert "10:30-11:30｜daily｜會議室(小)(3)預約" in out


def test_a_refused_move_is_never_reported_as_done(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "10:30", "11:30", "daily")
    google.refuse = True

    code, out = run()

    assert code == 1
    assert "沒有移成（Google 回應 HTTP 403），會議目前在：會議室(小)(3)預約" in out
    assert "已移動" not in out


def test_one_date_of_a_repeating_meeting_is_refused(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "10:30", "11:30", "daily")["recurringEventId"] = "series"

    code, out = run()

    assert code == 1
    assert "重複會議的其中一次，沒有移動" in out


def test_a_meeting_already_in_that_room_needs_nothing(google: FakeGoogle, run: Run) -> None:
    google.add(LARGE, "10:30", "11:30", "daily")

    code, out = run()

    assert code == 0
    assert "本來就在這一間" in out
