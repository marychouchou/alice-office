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

The system prompt alone does not stop the agent from repeating itself. Asked
"what meetings do I have today" in a session where that had been asked the day
before, gemma-4-26b copied yesterday's answer in 20 of 20 replays. Saying "look
again every time" up there fixed that wording but not "and tomorrow?", which it
answered with an invented "no meetings" (6 of 6). `annotate_message` therefore
puts the send time and the reminder on the message itself, next to the question.

Everything here except that annotation is day-precision on purpose. The text goes at the end of the system
prompt, so it only invalidates the provider's prefix cache once a day.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

# Fixed offset rather than ZoneInfo("Asia/Taipei"): Taiwan has no daylight
# saving, and this way the router image does not depend on tzdata.
TAIPEI = timezone(timedelta(hours=8))

_WEEKDAYS = "一二三四五六日"

# The skill holds the full procedure; the rules repeated here are the ones whose
# violation did the damage, for the turns where the agent skips it anyway —
# which it does when a handoff summary already looks like enough to go on.
#
# Both kinds of request name their first tool call. A lookup described only as an
# exception was not enough for gemma-4-26b: it queried the personal calendar and
# told the user there were no meetings, because those are booked on the rooms'
# calendars. Hearing "google calendar" pulled it to the Google tools again.
CALENDAR_SKILL_HINT = (
    "【行事曆】先分清楚是哪一種：\n"
    "1. 要建立、移動、修改、刪除會議，或訂會議室、邀請人：如果這段對話還沒讀過排會議的 skill，"
    "第一個工具呼叫必須是 skill_view(name='calendar-booking')，再照它的步驟做。"
    "交接摘要或記憶裡已經有會議室規則和行事曆 ID，也一樣要先讀。"
    "「下週三」這類說法照原話填給它的小程式換算，不要自己換成日期。"
    "會議室有自己的預約行事曆時，會議建在那裡，不是個人行事曆；"
    "新訂會議用 book_meetings 工具，它會查衝突、建立並核對；照它的輸出回報，"
    "沒有核對過就不能說已經排好。換會議室用 move_meeting 工具，不要自己建新的再刪舊的。\n"
    "2. 只是查，不要求任何變更（有什麼會議、某間會議室有沒有空；使用者說「google calendar」也算）："
    "不用讀 skill，也不用先查現在時間，直接用 list_meetings 工具，照輸出回答。"
    "問使用者自己的會議，scope 填 mine，只回答它列出來的；問會議室，scope 填 rooms。"
    "每次被問到都要重新查，就算這段對話裡問過一樣的問題、已經有答案也一樣："
    "那是當時查的，之後日期會變、會議也會改。這一輪沒有查過，就不能回答有哪些會議。"
    "顯示「失敗」是沒查到，不是沒有會議。"
)


def _week(label: str, monday: date) -> str:
    """List a week's days keyed by what a user calls them, e.g. 下週三＝2027-01-06.

    The phrase comes first because the agent has to look it up. With the date
    first — 2027-01-06（三） — it was seen landing one entry off and moving
    Thursday's meeting when asked for Wednesday's.
    """
    return "、".join(
        f"{label}{weekday}＝{(monday + timedelta(days=offset)).isoformat()}"
        for offset, weekday in enumerate(_WEEKDAYS)
    )


def _near_days(today: date) -> str:
    """List the days people name by distance, e.g. 明天＝2026-12-30（週三）.

    Not redundant with the week tables: asked about 明天 with only those, the
    agent answered for a day up to a week away in 3 of 10 runs.
    """
    days = ((-1, "昨天"), (0, "今天"), (1, "明天"), (2, "後天"))
    return "、".join(
        f"{label}＝{day.isoformat()}（週{_WEEKDAYS[day.weekday()]}）"
        for offset, label in days
        for day in (today + timedelta(days=offset),)
    )


# Worded as a condition so that small talk does not set off a calendar lookup.
# A shorter version inside the time stamp did exactly that.
_LOOK_AGAIN = (
    "（系統附註：這則訊息如果只是在問會議、行程或會議室，先呼叫一次 list_meetings，再照查到的回答；"
    "更早的對話裡查過的不算，日期照原話填，例如「下週三」。"
    "如果是要訂、移動、修改或取消會議，先 skill_view(name='calendar-booking')。都不是就忽略這行。）"
)


def annotate_message(text: str, now: datetime) -> str:
    """Add when a message was sent, and the reminder to look the calendar up again.

    The time stays in the session's history, which is what shows the agent that
    an older "today" was another day.

    Args:
        text: What the agent is about to be sent as the user's message.
        now: The current time, timezone-aware (any zone; it is converted).

    Returns:
        The text between a Taipei timestamp and the reminder.
    """
    local = now.astimezone(TAIPEI)
    return (
        f"[{local:%Y-%m-%d} 週{_WEEKDAYS[local.weekday()]} {local:%H:%M}] {text}\n\n{_LOOK_AGAIN}"
    )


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
        f"【日期】今天是 {today.isoformat()}（週{_WEEKDAYS[today.weekday()]}），台灣時間。\n"
        f"{_near_days(today)}\n"
        f"{_week('本週', monday)}\n"
        f"{_week('下週', monday + timedelta(days=7))}\n"
        "回答時，以及其他工具需要日期時，「明天」「這週」「下週二」一律查上面的表，年份也照表上的寫。"
        "但 list_meetings、book_meetings、move_meeting 會自己換算，直接填「下週二」這種原話，不要填日期。"
        "先前對話或交接摘要裡的日期可能已經過期，不能拿來推算今天。"
        "使用者訊息開頭的 [日期 時間] 和結尾的（系統附註）是系統加上的，不是使用者打的，"
        "回覆時不要提到，也不要照著加。\n"
        f"{CALENDAR_SKILL_HINT}"
    )
