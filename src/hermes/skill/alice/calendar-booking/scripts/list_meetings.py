"""List the user's meetings for some days, across every calendar at once. Read-only.

"Do I have meetings today?" took the agent four steps and ~90 seconds: read the
skill, list the calendars, query each one, then merge the answers. Asking only
the personal calendar was faster and wrong, because meetings booked in a room
live on that room's booking calendar.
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
    is_day_off,
    list_all,
    list_events,
    parse,
)


def involvement(item: dict, me: str) -> str:
    """How the user relates to an event, as a short note; empty when unknown."""
    people = {a.get("email", "").lower(): a for a in item.get("attendees", [])}
    if me in people:
        return "你已婉拒" if people[me].get("responseStatus") == "declined" else "你在名單上"
    return "你建立的" if item.get("creator", {}).get("email", "").lower() == me else ""


def describe(item: dict, day: date, where: str, me: str) -> tuple[str, str] | None:
    """One event as (sort key, line) for a day, or None when it is not on that day."""
    title = item.get("summary") or "（沒有標題）"
    note = involvement(item, me)
    tail = f"｜{where}" + (f"｜{note}" if note else "")
    if "date" in item["start"]:
        if not item["start"]["date"] <= day.isoformat() < item["end"]["date"]:
            return None
        return "", f"  整天｜{title}{tail}"
    start, end = parse(item["start"]["dateTime"]), parse(item["end"]["dateTime"])
    midnight = datetime.combine(day, time(), TAIPEI)
    if not (start < midnight + timedelta(days=1) and end > midnight):
        return None
    return f"{start:%H:%M}", f"  {start:%H:%M}-{end:%H:%M}｜{title}{tail}"


def report(first: date, last: date) -> str:
    """Build the day-by-day listing."""
    if not first <= last <= first + timedelta(days=MAX_DAYS):
        raise PlanError(f"日期範圍要由前到後，而且一次最多 {MAX_DAYS} 天。")
    begin = datetime.combine(first, time(), TAIPEI)
    until = datetime.combine(last + timedelta(days=1), time(), TAIPEI)
    calendars = list_all("/users/me/calendarList", {"maxResults": "250"})
    me = next((c["id"].lower() for c in calendars if c.get("primary")), "")
    names = {
        c["id"]: "個人行事曆" if c.get("primary") else calendar_name(c)
        for c in calendars
        if c.get("primary") or c["id"].endswith("@group.calendar.google.com")
    }
    ids = [*names, HOLIDAYS_ID]
    with ThreadPoolExecutor(max_workers=8) as pool:
        found = dict(zip(ids, pool.map(lambda i: list_events(i, begin, until), ids), strict=True))
    holidays = [i for i in found.pop(HOLIDAYS_ID) if is_day_off(i)]

    lines = [f"已查 {len(names)} 個行事曆：{'、'.join(names.values())}"]
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        off = [
            h["summary"]
            for h in holidays
            if h["start"]["date"] <= day.isoformat() < h["end"]["date"]
        ]
        heading = f"{day.isoformat()} 週{WEEKDAYS[day.weekday()]}"
        lines += ["", heading + (f"（國定假日 {'、'.join(off)}）" if off else "")]
        rows = [
            row
            for calendar_id, items in found.items()
            for item in items
            if (row := describe(item, day, names[calendar_id], me))
        ]
        lines += [text for _key, text in sorted(rows)] or ["  沒有會議"]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line."""
    parser = argparse.ArgumentParser(description="列出某段日期的會議（只查詢）")
    parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True)
    parser.add_argument("--to", dest="end", type=date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    try:
        text = report(args.start, args.end)
    except PlanError as exc:
        sys.stderr.write(f"失敗：{exc}\n")
        return 1
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
