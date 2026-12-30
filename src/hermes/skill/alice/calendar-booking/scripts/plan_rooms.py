"""Work out which meeting room is free on each day. Read-only: books nothing.

The agent kept getting this wrong by hand over a whole month: it misread busy
times, booked public holidays, and then reported everything as verified. This
does the date and overlap arithmetic. `book_rooms.py` books what it finds.

Standard library only, so it runs with any Python in the container.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

TOKENS_PATH = Path("/opt/google-workspace/tokens.json")
API = "https://www.googleapis.com/calendar/v3"
HOLIDAYS_ID = "zh-tw.taiwan#holiday@group.v.calendar.google.com"
TAIPEI = timezone(timedelta(hours=8))
WEEKDAYS = "一二三四五六日"
# Google rejects a free/busy query over a much longer range.
MAX_DAYS = 62


class PlanError(Exception):
    """A problem the agent has to act on, worded for the agent."""


@dataclass(frozen=True)
class Room:
    """A room as the user names it, and the calendars that say if it is taken."""

    label: str
    booking_id: str
    booking_name: str
    resource_ids: tuple[str, ...]


@dataclass(frozen=True)
class Event:
    """The part of a calendar event that matters for a clash."""

    title: str
    start: datetime
    end: datetime

    def overlaps(self, start: datetime, end: datetime) -> bool:
        """Whether any part of the event falls inside the slot."""
        return self.start < end and self.end > start


def call_google(path: str, params: dict[str, str], body: dict[str, object] | None = None) -> dict:
    """Make one Calendar API request and return the decoded JSON."""
    entry = next(iter(json.loads(TOKENS_PATH.read_text()).values()), {})
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    request = urllib.request.Request(  # noqa: S310 - fixed https host
        f"{API}{path}{query}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {entry.get('access_token', '')}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise PlanError(f"Google 回應 HTTP {exc.code}，沒有查到資料，不能當成有空。") from exc
    except urllib.error.URLError as exc:
        raise PlanError(f"連不到 Google（{exc.reason}），沒有查到資料，不能當成有空。") from exc


def list_all(path: str, params: dict[str, str]) -> list[dict]:
    """Collect every page of a list endpoint."""
    items: list[dict] = []
    token = ""
    while True:
        page = call_google(path, {**params, **({"pageToken": token} if token else {})})
        items += page.get("items", [])
        token = page.get("nextPageToken", "")
        if not token:
            return items


def list_events(calendar_id: str, start: datetime, end: datetime) -> list[dict]:
    """List a calendar's events in a range, with recurring ones expanded."""
    return list_all(
        f"/calendars/{urllib.parse.quote(calendar_id, safe='')}/events",
        {
            "timeMin": start.isoformat(),
            "timeMax": end.isoformat(),
            "singleEvents": "true",
            "maxResults": "2500",
        },
    )


def find_room(label: str, calendars: list[dict]) -> Room:
    """Match the user's word for a room (小) to its booking and resource calendars."""

    def named(text: str) -> list[dict]:
        return [
            c for c in calendars if text in calendar_name(c).replace("（", "(").replace("）", ")")
        ]

    matches = (named(f"({label})") if len(label) == 1 else []) or named(label)
    booking = [c for c in matches if c["id"].endswith("@group.calendar.google.com")]
    booking = [c for c in booking if "預約" in calendar_name(c)] or booking
    if len(booking) != 1:
        names = "、".join(calendar_name(c) for c in (booking or calendars))
        reason = "符合不只一個" if booking else "找不到"
        raise PlanError(f"「{label}」{reason}預約行事曆，請用更完整的名稱。候選：{names}")
    resources = tuple(c["id"] for c in matches if c["id"].endswith("@resource.calendar.google.com"))
    return Room(label, booking[0]["id"], calendar_name(booking[0]), resources)


def calendar_name(calendar: dict) -> str:
    """The name the user sees for a calendar."""
    return str(calendar.get("summaryOverride") or calendar.get("summary") or "")


def load_holidays(start: datetime, end: datetime) -> dict[date, str]:
    """Public holidays in the range. The same calendar also lists working-day festivals."""
    holidays: dict[date, str] = {}
    for item in list_events(HOLIDAYS_ID, start, end):
        if is_day_off(item):
            day = date.fromisoformat(item["start"]["date"])
            while day < date.fromisoformat(item["end"]["date"]):
                holidays[day] = str(item.get("summary", "國定假日"))
                day += timedelta(days=1)
    return holidays


def is_day_off(item: dict) -> bool:
    """Whether a holiday-calendar entry is a public holiday rather than a festival."""
    return "date" in item.get("start", {}) and "國定假日" in str(item.get("description", ""))


def load_busy(rooms: list[Room], start: datetime, end: datetime) -> dict[str, list[Event]]:
    """Busy times per room label, from its booking and resource calendars together."""
    ids = {i: room.label for room in rooms for i in (room.booking_id, *room.resource_ids)}
    result = call_google(
        "/freeBusy",
        {},
        {
            "timeMin": start.isoformat(),
            "timeMax": end.isoformat(),
            "items": [{"id": i} for i in ids],
        },
    )
    busy: dict[str, list[Event]] = {room.label: [] for room in rooms}
    for calendar_id, label in ids.items():
        answer = result["calendars"].get(calendar_id, {"errors": "missing"})
        if answer.get("errors"):
            raise PlanError(f"查不到「{label}」的行事曆 {calendar_id}，不能當成有空。")
        busy[label] += [Event("", parse(b["start"]), parse(b["end"])) for b in answer["busy"]]
    return busy


def load_booked(rooms: list[Room], start: datetime, end: datetime) -> dict[str, list[Event]]:
    """Timed events on each room's booking calendar, to find the meeting itself."""
    return {
        room.label: [
            Event(
                str(i.get("summary", "")),
                parse(i["start"]["dateTime"]),
                parse(i["end"]["dateTime"]),
            )
            for i in list_events(room.booking_id, start, end)
            if "dateTime" in i.get("start", {}) and i.get("transparency") != "transparent"
        ]
        for room in rooms
    }


def parse(value: str) -> datetime:
    """Parse an API timestamp into Taiwan time."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TAIPEI)


@dataclass(frozen=True)
class Day:
    """What to do about one day: the count it adds to, its wording, the room to book."""

    slot: tuple[datetime, datetime]
    kind: str
    text: str
    room: Room | None


def assess(args: argparse.Namespace) -> tuple[list[Room], list[Day]]:
    """Look at every requested day as the calendars stand now."""
    first, last = args.start, args.end
    if not first <= last <= first + timedelta(days=MAX_DAYS):
        raise PlanError(f"日期範圍要由前到後，而且一次最多 {MAX_DAYS} 天。")
    begin = datetime.combine(first, time(), TAIPEI)
    until = datetime.combine(last + timedelta(days=1), time(), TAIPEI)
    calendars = list_all("/users/me/calendarList", {"maxResults": "250"})
    rooms = [find_room(label, calendars) for label in args.rooms]
    holidays = {} if args.include_holidays else load_holidays(begin, until)
    busy = load_busy(rooms, begin, until)
    booked = load_booked(rooms, begin, until)
    wanted = args.days or (WEEKDAYS if first == last else WEEKDAYS[:5])
    days = []
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        if WEEKDAYS[day.weekday()] not in wanted:
            continue
        slot = (
            datetime.combine(day, args.time[0], TAIPEI),
            datetime.combine(day, args.time[1], TAIPEI),
        )
        days.append(Day(slot, *judge_day(args.title, slot, rooms, holidays, busy, booked)))
    if not days:
        raise PlanError(f"這段日期裡沒有星期{'、'.join(wanted)}，沒有可以排的日子。")
    return rooms, days


def day_name(day: date) -> str:
    """A date with its weekday, so a wrong one stands out."""
    return f"{day.isoformat()} 週{WEEKDAYS[day.weekday()]}"


def plan(args: argparse.Namespace) -> str:
    """Build the whole report."""
    rooms, days = assess(args)
    lines = [
        f"{r.label} = {r.booking_name}（另查 {len(r.resource_ids)} 個資源行事曆）" for r in rooms
    ]
    lines += ["", *(f"{day_name(d.slot[0].date())}  {d.text}" for d in days)]
    counts = {
        kind: sum(d.kind == kind for d in days)
        for kind in ("已經有", "要建立", "全滿", "國定假日", "有問題")
    }
    lines += ["", "合計：" + "、".join(f"{k} {v} 天" for k, v in counts.items())]
    if counts["要建立"]:
        # Read right before booking, which is when the agent forgot the second
        # room and still reported the whole month as booked.
        lines += [
            "",
            "還沒有建立任何會議。要建立就用 book_meetings 工具，填同樣的日期、時間、名稱和會議室。",
        ]
    return "\n".join(lines)


def judge_day(
    title: str,
    slot: tuple[datetime, datetime],
    rooms: list[Room],
    holidays: dict[date, str],
    busy: dict[str, list[Event]],
    booked: dict[str, list[Event]],
) -> tuple[str, str, Room | None]:
    """Decide one day: (count to add to, text to print, room to book or None)."""
    mine = [
        r for r in rooms for e in booked[r.label] if (e.title, e.start, e.end) == (title, *slot)
    ]
    if mine:
        places = "、".join(r.label for r in mine)
        others = [
            e.title for r in mine for e in booked[r.label] if e.title != title and e.overlaps(*slot)
        ]
        holiday = holidays.get(slot[0].date())
        problems = [
            *([f"建了 {len(mine)} 筆"] if len(mine) > 1 else []),
            *([f"跟「{'」「'.join(others)}」衝突"] if others else []),
            *([f"當天是國定假日 {holiday}"] if holiday else []),
        ]
        if problems:
            return "有問題", f"有問題：已在 {places}，但{'，'.join(problems)}", None
        return "已經有", f"已經有，在 {places}", None
    similar = [
        f"{room.label} {e.start:%H:%M}-{e.end:%H:%M}「{e.title}」"
        for room in rooms
        for e in booked[room.label]
        if e.start.date() == slot[0].date() and is_similar(e.title, title)
    ]
    if similar:
        return "有問題", f"有問題：當天已有 {'、'.join(similar)}，先問使用者", None
    if slot[0].date() in holidays:
        return "國定假日", f"不排，國定假日 {holidays[slot[0].date()]}", None
    taken: list[str] = []
    for room in rooms:
        if not any(e.overlaps(*slot) for e in busy[room.label]):
            note = f"（{'、'.join(taken)} 有衝突）" if taken else ""
            return "要建立", f"→ {room.label}{note}", room
        taken.append(room.label)
    return "全滿", f"全滿（{'、'.join(taken)} 都有衝突），先不排，問使用者", None


def is_similar(one: str, other: str) -> bool:
    """Whether two titles look like one meeting, e.g. (RD) daily meeting and RD daily meeting."""
    a, b = ("".join(c for c in t.casefold() if c.isalnum()) for t in (one, other))
    return bool(a and b) and (a in b or b in a)


def today() -> date:
    """Today in Taipei; the container clock runs in UTC."""
    return datetime.now(TAIPEI).date()


def parse_day(value: str) -> date:
    """Read YYYY-MM-DD, or a day the way the user says it: 明天, 本週五, 下週三.

    The agent passes the user's words through. Left to convert them itself it
    sometimes took the next day over, even with a date table in front of it, and
    then moved or booked the wrong day's meeting.
    """
    word = value.strip().replace("星期", "週").replace("禮拜", "週").replace("周", "週")
    near = {"昨天": -1, "今天": 0, "明天": 1, "後天": 2}
    if word in near:
        return today() + timedelta(days=near[word])
    if match := re.fullmatch(r"(本|這|上|下+)個?週([一二三四五六日天])", word):
        which, weekday = match.groups()
        weeks = {"本": 0, "這": 0, "上": -1}.get(which, len(which))
        monday = today() - timedelta(days=today().weekday())
        offset = WEEKDAYS.index(weekday.replace("天", "日"))
        return monday + timedelta(weeks=weeks, days=offset)
    try:
        return date.fromisoformat(word)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"看不懂日期「{value}」，請寫 2027-01-06、明天、本週五或下週三這種格式"
        ) from None


def parse_slot(value: str) -> tuple[time, time]:
    """Parse 10:30-11:30."""
    start, end = (time.fromisoformat(part.strip()) for part in value.split("-"))
    if start >= end:
        raise ValueError(value)
    return start, end


def meeting_parser(description: str) -> argparse.ArgumentParser:
    """The options that describe a meeting, shared with book_rooms.py."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--from", dest="start", type=parse_day, required=True)
    parser.add_argument("--to", dest="end", type=parse_day, required=True)
    parser.add_argument("--time", type=parse_slot, required=True, help="10:30-11:30")
    parser.add_argument("--title", required=True, help="會議名稱，一字不差")
    parser.add_argument("--rooms", nargs="+", required=True, help="照優先順序，例如 小 中 大")
    parser.add_argument("--days", default="", help="星期幾要排，預設週一到週五；只排一天就是那天")
    parser.add_argument("--include-holidays", action="store_true", help="國定假日也要排")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line."""
    parser = meeting_parser("算出每一天該用哪間會議室（只查詢，不建立）")
    try:
        report = plan(parser.parse_args(argv))
    except PlanError as exc:
        sys.stderr.write(f"失敗：{exc}\n")
        return 1
    sys.stdout.write(report + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
