"""Move one booked meeting to another room, then report where it really is.

Moving used to be two steps for the agent, book the new room and delete the old
event. It forgot the second, changed only the location text, or deleted both,
and said "moved" each time. Google moves an event between calendars in a single
request, so it is always in exactly one room.
"""

from __future__ import annotations

import argparse
import sys
import urllib.parse
from collections.abc import Sequence
from datetime import datetime, time, timedelta

# See list_meetings.py: a __pycache__ here would look like a user edit.
sys.dont_write_bytecode = True

import plan_rooms  # noqa: E402
from list_meetings import involvement  # noqa: E402
from plan_rooms import (  # noqa: E402
    TAIPEI,
    PlanError,
    calendar_name,
    day_name,
    find_room,
    is_similar,
    list_all,
    list_events,
    load_busy,
    parse,
    parse_day,
)


def describe(name: str, item: dict) -> str:
    """One event as 10:30-11:30｜title｜room."""
    start, end = (parse(item[key]["dateTime"]) for key in ("start", "end"))
    return f"{start:%H:%M}-{end:%H:%M}｜{item.get('summary', '')}｜{name}"


def pick(found: list[tuple[str, dict]], names: dict[str, str], args: argparse.Namespace) -> tuple:
    """Choose the one event the user means, or explain why there is not exactly one."""
    matches = [f for f in found if f[1].get("summary") == args.title] or [
        f for f in found if is_similar(args.title, str(f[1].get("summary", "")))
    ]
    if args.start:
        matches = [f for f in matches if parse(f[1]["start"]["dateTime"]).time() == args.start]
    if len(matches) == 1:
        return matches[0]
    listed = "\n".join(f"  {describe(names[c], i)}" for c, i in matches or found) or "  沒有會議"
    reason = "符合的不只一場，請問使用者是哪一場，再填 start" if matches else "找不到這場會議"
    raise PlanError(f"{day_name(args.day)} {reason}。沒有移動任何會議。那天有：\n{listed}")


def move(args: argparse.Namespace) -> str:
    """Move the meeting and describe the result as the calendars show it."""
    calendars = list_all("/users/me/calendarList", {"maxResults": "250"})
    me = next((c["id"].lower() for c in calendars if c.get("primary")), "")
    room = find_room(args.to, calendars)
    names = {
        c["id"]: calendar_name(c)
        for c in calendars
        if c["id"].endswith("@group.calendar.google.com") and "#holiday" not in c["id"]
    }
    begin = datetime.combine(args.day, time(), TAIPEI)
    window = begin, begin + timedelta(days=1)

    def look() -> list[tuple[str, dict]]:
        return [
            (calendar_id, item)
            for calendar_id in names
            for item in list_events(calendar_id, *window)
            if "dateTime" in item["start"]
        ]

    source, item = pick(look(), names, args)
    what = f"{day_name(args.day)} {describe(names[source], item)}"
    if source == room.booking_id:
        return f"不用移動，這場會議本來就在這一間：{what}"
    if not involvement(item, me):
        raise PlanError(f"這場是別人訂的，沒有移動，請使用者找訂的人處理：{what}")
    if item.get("recurringEventId"):
        raise PlanError(f"這場是重複會議的其中一次，沒有移動，請使用者在 Google 日曆上改：{what}")
    start, end = (parse(item[key]["dateTime"]) for key in ("start", "end"))
    if any(b.overlaps(start, end) for b in load_busy([room], *window)[room.label]):
        raise PlanError(f"{room.booking_name} 那個時段已經有人，沒有移動，會議還在原處：{what}")

    path = "/".join(urllib.parse.quote(part, safe="") for part in (source, "events", item["id"]))
    problem = ""
    try:
        plan_rooms.call_google(f"/calendars/{path}/move", {"destination": room.booking_id}, {})
    except PlanError as exc:
        problem = str(exc).split("，")[0]
    try:
        now = [c for c, i in look() if i.get("id") == item["id"]]
    except PlanError as exc:
        raise PlanError("移動後核對時沒有查到資料，不要說已經移好。請再執行一次來確認。") from exc
    if now != [room.booking_id]:
        where = "、".join(names[c] for c in now) or "找不到"
        raise PlanError(f"沒有移成（{problem or '原因不明'}），會議目前在：{where}。原本是：{what}")
    return (
        f"已移動，並重新讀取行事曆核對過。\n{day_name(args.day)} "
        f"{describe(room.booking_name, item)}（原本在 {names[source]}，那邊已經空出來）"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line."""
    parser = argparse.ArgumentParser(description="把一場會議移到另一間會議室，再核對結果")
    parser.add_argument("--title", required=True)
    parser.add_argument("--day", type=parse_day, required=True)
    parser.add_argument("--to", required=True, help="要移去的會議室，例如 大")
    parser.add_argument("--start", type=time.fromisoformat, help="開始時間，同名會議不只一場才需要")
    try:
        text = move(parser.parse_args(argv))
    except PlanError as exc:
        sys.stderr.write(f"失敗：{exc}\n")
        return 1
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
