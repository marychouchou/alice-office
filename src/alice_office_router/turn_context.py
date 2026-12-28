"""What the router tells the agent about *this* turn: today's date, and how to book.

Hermes states the date once, as `Conversation started: <date>`, when a session
opens, and the room containers run in UTC. A session lives for days, and a
rotated one starts from a handoff summary whose dates often carry no year, so
the agent kept guessing: twice in late 2026 it booked a user's "next week"
into 2025. Doing calendar arithmetic is also something the deployed model is
simply bad at. This module hands it a finished table instead.

The skill pointer lives here for the same reason. The booking procedure is an
image-level skill (src/hermes/skill/alice/calendar-booking/SKILL.md), but the
agent does not open skills on its own: in 20 sessions of a room that did
nothing but book meetings, it never once called skill_view.

Everything is day-precision on purpose. The text goes at the end of the system
prompt, so it only invalidates the provider's prefix cache once a day.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

# Fixed offset rather than ZoneInfo("Asia/Taipei"): Taiwan has no daylight
# saving, and this way the router image does not depend on tzdata.
TAIPEI = timezone(timedelta(hours=8))

_WEEKDAYS = "一二三四五六日"

CALENDAR_SKILL_HINT = (
    "【行事曆】要建立、移動、修改或刪除行事曆活動（包括訂會議室）時，"
    "先呼叫 skill_view(name='calendar-booking')，再照它的步驟做；這段對話已經讀過就不用重讀。"
)


def _day(day: date) -> str:
    """Format one day as an ISO date with its weekday, e.g. 2026-12-28（一）."""
    return f"{day.isoformat()}（{_WEEKDAYS[day.weekday()]}）"


def _week(monday: date) -> str:
    """Format the seven days starting at a Monday, separated by 、."""
    return "、".join(_day(monday + timedelta(days=offset)) for offset in range(7))


def build_turn_context(now: datetime) -> str:
    """Build the date table and calendar pointer appended to every agent turn.

    Args:
        now: The current time, timezone-aware (any zone; it is converted).

    Returns:
        A system-prompt fragment, identical for every call on the same
        Taipei calendar day.
    """
    today = now.astimezone(TAIPEI).date()
    monday = today - timedelta(days=today.weekday())
    return (
        f"【日期】今天是 {_day(today)}，台灣時間。\n"
        f"本週：{_week(monday)}\n"
        f"下週：{_week(monday + timedelta(days=7))}\n"
        "「今天」「這週」「下週二」這類說法一律查上面的表，年份也照表上的寫。"
        "先前對話或交接摘要裡的日期可能已經過期，不能拿來推算今天。\n"
        f"{CALENDAR_SKILL_HINT}"
    )
