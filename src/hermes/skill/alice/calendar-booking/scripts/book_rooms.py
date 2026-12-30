"""Book a meeting on every requested day, then report what the calendars really hold.

Left to do this in steps, the agent booked the first room of a month, forgot the
second one, and told the user everything was booked. Here one run checks, books
and reads the calendars again, and the report comes from that second reading.

It only ever adds events. Running it twice is safe: days that already have the
meeting are left alone.
"""

from __future__ import annotations

import argparse
import sys
import urllib.parse
from collections.abc import Sequence

# See list_meetings.py: a __pycache__ here would look like a user edit.
sys.dont_write_bytecode = True

import plan_rooms  # noqa: E402
from plan_rooms import Day, PlanError, Room, assess, day_name, meeting_parser  # noqa: E402


def create(title: str, day: Day, room: Room, attendees: Sequence[str]) -> str:
    """Create one event; return an empty string, or why it failed."""
    start, end = day.slot
    body: dict[str, object] = {
        "summary": title,
        "start": {"dateTime": start.isoformat(), "timeZone": "Asia/Taipei"},
        "end": {"dateTime": end.isoformat(), "timeZone": "Asia/Taipei"},
    }
    if attendees:
        body["attendees"] = [{"email": email} for email in attendees]
    path = f"/calendars/{urllib.parse.quote(room.booking_id, safe='')}/events"
    try:
        plan_rooms.call_google(path, {"sendUpdates": "all"} if attendees else {}, body)
    except PlanError as exc:
        return str(exc).split("，")[0]
    return ""


def book(args: argparse.Namespace) -> str:
    """Book the free days and describe the result day by day."""
    _rooms, before = assess(args)
    errors = {
        day.slot[0].date(): create(args.title, day, day.room, args.attendees)
        for day in before
        if day.room
    }
    try:
        _rooms, after = assess(args)
    except PlanError as exc:
        sent = sum(not error for error in errors.values())
        raise PlanError(
            f"已送出 {sent} 天的會議，但核對時{exc} 不要說已經排好，也不要重建："
            "用同樣的參數再執行一次，已經有的會跳過。"
        ) from exc

    scope = "只處理了 " + " 到 ".join(dict.fromkeys(map(day_name, (args.start, args.end))))
    lines, missing = [f"{scope}。已重新讀取行事曆核對，實際結果：", ""], []
    counts = {"這次建立": 0, "原本就有": 0, "國定假日不排": 0}
    for day in after:
        when = day.slot[0].date()
        if day.kind == "已經有":
            note = "這次建立" if when in errors else "原本就有"
            counts[note] += 1
            lines.append(f"{day_name(when)}  有，{day.text.removeprefix('已經有，')}（{note}）")
        elif day.kind == "國定假日":
            counts["國定假日不排"] += 1
            lines.append(f"{day_name(when)}  {day.text}")
        else:
            reason = f"沒有建成：{errors.get(when) or '行事曆上找不到'}" if day.room else day.text
            missing.append(day_name(when))
            lines.append(f"{day_name(when)}  {reason}")
    lines += ["", "合計：" + "、".join(f"{k} {v} 天" for k, v in counts.items())]
    if missing:
        lines.append(f"還沒排好 {len(missing)} 天：{'、'.join(missing)}。要跟使用者說明原因並問怎麼處理。")
    elif counts["這次建立"] or counts["原本就有"]:
        lines.append("上面列出的日子都排好了，沒列出的日子沒有處理。")
    else:
        lines.append("沒有排任何一天，因為都是國定假日。")
    if args.attendees and counts["原本就有"]:
        lines.append("原本就有的會議沒有更動，也沒有加上這次的出席者。")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line."""
    parser = meeting_parser("查衝突、建立會議，再核對結果")
    parser.add_argument("--attendees", nargs="*", default=[], help="要邀請的 email")
    try:
        report = book(parser.parse_args(argv))
    except PlanError as exc:
        sys.stderr.write(f"失敗：{exc}\n")
        return 1
    sys.stdout.write(report + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
