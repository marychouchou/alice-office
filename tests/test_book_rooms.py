"""Tests for the calendar-booking skill's one-call booking (no network)."""

from __future__ import annotations

import sys
import urllib.parse
from collections.abc import Callable
from pathlib import Path

import pytest

sys.path.insert(
    0, str(Path(__file__).parent.parent / "src/hermes/skill/alice/calendar-booking/scripts")
)
import book_rooms  # noqa: E402
import plan_rooms  # noqa: E402

SMALL, LARGE = "s@group.calendar.google.com", "l@group.calendar.google.com"
Run = Callable[..., tuple[int, str]]


class FakeGoogle:
    """A calendar that remembers what was booked on it."""

    def __init__(self) -> None:
        self.events: dict[str, list[dict]] = {SMALL: [], LARGE: [], plan_rooms.HOLIDAYS_ID: []}
        self.posts: list[tuple[str, dict, dict]] = []
        self.refuse: set[str] = set()
        self.reads_fail_after_booking = False

    def add(self, calendar: str, day: str, start: str, end: str, title: str) -> None:
        self.events[calendar].append(
            {
                "summary": title,
                "start": {"dateTime": f"{day}T{start}:00+08:00"},
                "end": {"dateTime": f"{day}T{end}:00+08:00"},
            }
        )

    def __call__(self, path: str, params: dict, body: dict | None = None) -> dict:
        if path == "/users/me/calendarList":
            if self.reads_fail_after_booking and self.posts:
                raise plan_rooms.PlanError("Google 回應 HTTP 500，沒有查到資料，不能當成有空。")
            names = {SMALL: "會議室(小)(3)預約", LARGE: "會議室(大)(10)預約"}
            return {"items": [{"id": i, "summary": n} for i, n in names.items()]}
        if path == "/freeBusy":
            assert body is not None
            return {"calendars": {i["id"]: self._busy(i["id"]) for i in body["items"]}}
        calendar = urllib.parse.unquote(path.split("/")[2])
        if body is None:
            return {"items": self.events[calendar]}
        self.posts.append((calendar, params, body))
        if body["start"]["dateTime"][:10] in self.refuse:
            raise plan_rooms.PlanError("Google 回應 HTTP 403，沒有查到資料，不能當成有空。")
        self.events[calendar].append(body)
        return body

    def _busy(self, calendar: str) -> dict:
        return {
            "busy": [
                {"start": e["start"]["dateTime"], "end": e["end"]["dateTime"]}
                for e in self.events[calendar]
            ]
        }


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> FakeGoogle:
    fake = FakeGoogle()
    monkeypatch.setattr(plan_rooms, "call_google", fake)
    return fake


@pytest.fixture
def run(google: FakeGoogle, capsys: pytest.CaptureFixture[str]) -> Run:
    def _run(start: str, end: str, *extra: str) -> tuple[int, str]:
        meeting = ["--time", "10:30-11:30", "--title", "daily", "--rooms", "小", "大"]
        code = book_rooms.main(["--from", start, "--to", end, *meeting, *extra])
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return _run


def test_books_every_day_across_rooms_in_one_run(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "2027-03-02", "10:00", "11:00", "platform")

    code, out = run("2027-03-02", "2027-03-04")

    assert code == 0
    assert [(c, b["start"]["dateTime"][:10]) for c, _, b in google.posts] == [
        (LARGE, "2027-03-02"),
        (SMALL, "2027-03-03"),
        (SMALL, "2027-03-04"),
    ]
    assert "2027-03-02 週二  有，在 大（這次建立）" in out
    assert "只處理了 2027-03-02 週二 到 2027-03-04 週四" in out
    assert "都排好了" in out


def test_running_it_twice_books_nothing_more(google: FakeGoogle, run: Run) -> None:
    run("2027-03-02", "2027-03-03")

    out = run("2027-03-02", "2027-03-03")[1]

    assert len(google.posts) == 2
    assert "原本就有 2 天" in out


def test_a_day_google_refused_is_reported_as_missing(google: FakeGoogle, run: Run) -> None:
    google.refuse = {"2027-03-03"}

    out = run("2027-03-02", "2027-03-04")[1]

    assert "2027-03-03 週三  沒有建成：Google 回應 HTTP 403" in out
    assert "還沒排好 1 天：2027-03-03 週三" in out
    assert "都排好了" not in out


def test_full_and_doubtful_days_are_left_for_the_user(google: FakeGoogle, run: Run) -> None:
    google.add(SMALL, "2027-03-02", "10:00", "11:00", "platform")
    google.add(LARGE, "2027-03-02", "10:00", "12:00", "board")
    google.add(SMALL, "2027-03-03", "15:00", "16:00", "RD daily")

    out = run("2027-03-02", "2027-03-03")[1]

    assert google.posts == []
    assert "還沒排好 2 天" in out


def test_does_not_claim_success_when_it_could_not_check(google: FakeGoogle, run: Run) -> None:
    google.reads_fail_after_booking = True

    code, out = run("2027-03-02", "2027-03-02")

    assert code == 1
    assert "不要說已經排好" in out


def test_invites_only_when_asked(google: FakeGoogle, run: Run) -> None:
    run("2027-03-02", "2027-03-02")
    run("2027-03-03", "2027-03-03", "--attendees", "a@example.com")

    assert google.posts[0][1] == {} and "attendees" not in google.posts[0][2]
    assert google.posts[1][1] == {"sendUpdates": "all"}
    assert google.posts[1][2]["attendees"] == [{"email": "a@example.com"}]
