"""List meetings for some days, across every calendar at once. Read-only.

"Do I have meetings today?" took the agent four steps and ~90 seconds: read the
skill, list the calendars, query each one, then merge the answers. Asking only
the personal calendar was faster and wrong, because meetings booked in a room
live on that room's booking calendar.

Those calendars also hold everybody else's meetings, so by default only the
user's own are listed. Listing all of them with a note on each had the agent
present a colleague's interview and a board meeting as the user's day.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta

# A __pycache__ here would make Hermes treat the room's copy of this skill as
# edited by the user, and stop updating it.
sys.dont_write_bytecode = True

from plan_rooms import (  # noqa: E402
    HOLIDAYS_ID,
    MAX_DAYS,
    TAIPEI,
    WEEKDAYS,
    PlanError,
    calendar_name,
    find_room,
    is_day_off,
    list_all,
    list_events,
    parse,
    parse_day,
)

SCOPE_NOTES = {
    "mine": (
        "只列使用者自己的會議：他建立的、名單上有他的、在他個人行事曆上的。"
        "回答時只講下面這些；之前對話裡列過、下面沒有的，是別人的會議或已經改掉了，不要再提。"
        "這裡看不出會議室有沒有空，要查會議室或別人訂的會議，scope 改填 rooms。"
    ),
    "rooms": "列出會議室的所有會議。標「別人訂的」跟使用者無關，不要說成是使用者的會議。"
        "誰訂的照「建立者」回答，不要從會議名稱猜。",
}


def involvement(item: dict, me: str) -> str:
    """How the user relates to an event, as a short note; empty when unknown."""
    people = {a.get("email", "").lower(): a for a in item.get("attendees", [])}
    if me in people:
        return "你已婉拒" if people[me].get("responseStatus") == "declined" else "你在名單上"
    return "你建立的" if item.get("creator", {}).get("email", "").lower() == me else ""


def booked_by(item: dict) -> str:
    """Name who booked somebody else's meeting; left out, the agent made a name up."""
    return f"別人訂的，建立者 {item.get('creator', {}).get('email') or '不明'}"


def split_by_owner(
    found: dict[str, list[dict]], me: str
) -> tuple[list[tuple[str, dict, str]], list[tuple[str, dict, str]]]:
    """Sort events into (the user's own, everybody else's), as (calendar, event, note).

    Anything on the personal calendar is the user's, which also covers being
    invited through a mailing list. Google puts a copy of an invitation there,
    so a meeting that also sits on a room's calendar is kept once, with its room.
    """

    def key(item: dict) -> tuple[str, str]:
        return str(item.get("iCalUID") or item.get("id") or id(item)), str(item["start"])

    personal = {key(item): item for item in found.get(me, [])}
    mine, others = [], []
    for calendar_id, items in found.items():
        for item in items if calendar_id != me else []:
            copy = personal.pop(key(item), None)
            note = involvement(item, me) or (involvement(copy, me) or "你在名單上" if copy else "")
            (mine if note else others).append((calendar_id, item, note or booked_by(item)))
    return mine + [(me, item, involvement(item, me)) for item in personal.values()], others


def describe(item: dict, day: date, where: str, note: str) -> tuple[str, str] | None:
    """One event as (sort key, line) for a day, or None when it is not on that day."""
    title = item.get("summary") or "（沒有標題）"
    tail = "".join(f"｜{part}" for part in (where, note) if part)
    if "date" in item["start"]:
        if not item["start"]["date"] <= day.isoformat() < item["end"]["date"]:
            return None
        return "", f"  整天｜{title}{tail}"
    start, end = parse(item["start"]["dateTime"]), parse(item["end"]["dateTime"])
    midnight = datetime.combine(day, time(), TAIPEI)
    if not (start < midnight + timedelta(days=1) and end > midnight):
        return None
    return f"{start:%H:%M}", f"  {start:%H:%M}-{end:%H:%M}｜{title}{tail}"


def by_owner(
    day: date, mine: list[tuple[str, dict, str]], names: dict[str, str]
) -> list[str]:
    """The user's own meetings on a day, in time order."""
    rows = [r for c, item, note in mine if (r := describe(item, day, names[c], note))]
    return [text for _key, text in sorted(rows)] or ["  沒有你的會議"]


def by_room(day: date, events: list[tuple[str, dict, str]], names: dict[str, str]) -> list[str]:
    """Every calendar's meetings on a day, under its own heading.

    In one list sorted by time, the agent asked about one room overlooked its
    meeting and said the room was free (6 of 10 replays).
    """
    lines = []
    for calendar_id, name in names.items():
        rows = [r for c, i, n in events if c == calendar_id and (r := describe(i, day, "", n))]
        lines.append(f"  【{name}】" + ("" if rows else "沒有會議"))
        lines += [f"  {text}" for _key, text in sorted(rows)]
    return lines


def report(first: date, last: date, scope: str, room: str = "") -> str:
    """Build the day-by-day listing of the user's meetings, or of the rooms' (or one room's)."""
    if not first <= last <= first + timedelta(days=MAX_DAYS):
        raise PlanError(f"日期範圍要由前到後，而且一次最多 {MAX_DAYS} 天。")
    begin = datetime.combine(first, time(), TAIPEI)
    until = datetime.combine(last + timedelta(days=1), time(), TAIPEI)
    calendars = list_all("/users/me/calendarList", {"maxResults": "250"})
    me = next((c["id"].lower() for c in calendars if c.get("primary")), "")
    names = {
        c["id"].lower() if c.get("primary") else c["id"]: "個人行事曆" if c.get("primary") else calendar_name(c)
        for c in calendars
        if c.get("primary") or c["id"].endswith("@group.calendar.google.com")
    }
    ids = [*names, HOLIDAYS_ID]
    with ThreadPoolExecutor(max_workers=8) as pool:
        found = dict(zip(ids, pool.map(lambda i: list_events(i, begin, until), ids), strict=True))
    holidays = [i for i in found.pop(HOLIDAYS_ID) if is_day_off(i)]

    if not me:
        raise PlanError("找不到使用者的個人行事曆，分不出哪些是他的會議。")
    mine, others = split_by_owner(found, me)
    if scope == "rooms" and room:
        wanted = find_room(room, calendars)
        names = {wanted.booking_id: wanted.booking_name}

    lines = [f"已查 {len(names)} 個行事曆：{'、'.join(names.values())}", SCOPE_NOTES[scope]]
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        off = [
            h["summary"]
            for h in holidays
            if h["start"]["date"] <= day.isoformat() < h["end"]["date"]
        ]
        heading = f"{day.isoformat()} 週{WEEKDAYS[day.weekday()]}"
        lines += ["", heading + (f"（國定假日 {'、'.join(off)}）" if off else "")]
        if scope == "mine":
            lines += by_owner(day, mine, names)
        else:
            lines += by_room(day, mine + others, names)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line."""
    parser = argparse.ArgumentParser(description="列出某段日期的會議（只查詢）")
    parser.add_argument("--from", dest="start", type=parse_day, required=True)
    parser.add_argument("--to", dest="end", type=parse_day, required=True)
    parser.add_argument("--scope", choices=tuple(SCOPE_NOTES), default="mine")
    parser.add_argument("--room", default="", help="只看某一間會議室，例如 中")
    args = parser.parse_args(argv)
    try:
        text = report(args.start, args.end, args.scope, args.room)
    except PlanError as exc:
        sys.stderr.write(f"失敗：{exc}\n")
        return 1
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
