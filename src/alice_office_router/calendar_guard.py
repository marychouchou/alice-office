"""Catch an answer about the calendar that was given without looking at it.

A session lives for days, and the deployed model likes to reuse an answer it
finds there: a user asking about today's meetings was given the previous day's.
Telling it to look again (turn_context) brought that from every time down to
about one in ten, which is still a wrong schedule every tenth question. Whether
a turn used any tool is a fact the router has, so it checks instead of trusting.

Pure functions only: core decides what to do with the verdict.
"""

from __future__ import annotations

import re

_TOPIC = r"(?:會議|行程|行事曆|預約|排程|meeting)"
_TIME_RANGE = re.compile(r"\d{1,2}[:：]\d{2}\s*[-–—~～至到]+\s*\d{1,2}[:：]\d{2}")  # noqa: RUF001
_MENTIONS_TOPIC = re.compile(_TOPIC, re.IGNORECASE)
_SAYS_NONE = re.compile(
    rf"(?:沒有|沒|查不到|無)[^。！？\n]{{0,12}}{_TOPIC}"  # noqa: RUF001
    rf"|{_TOPIC}[^。！？\n]{{0,16}}(?:是空的|有空|沒有被|都空)",  # noqa: RUF001
    re.IGNORECASE,
)

UNVERIFIED_NOTE = "（提醒：這次沒有成功重新查詢行事曆，以上內容請以 Google 日曆為準。）"


def is_unchecked_schedule(text: str | None, tool_calls: int | None) -> bool:
    """Whether a reply states what is on a calendar though no tool was used.

    Args:
        text: The agent's reply.
        tool_calls: How many tools the turn used, None when that is unknown.

    Returns:
        True only when the turn is known to have used no tool and the reply
        lists a meeting with its times, or says there is none.
    """
    if text is None or tool_calls != 0:
        return False
    listed = _TIME_RANGE.search(text) and _MENTIONS_TOPIC.search(text)
    return bool(listed or _SAYS_NONE.search(text))


def recheck_prompt(question: str) -> str:
    """Build the message that sends the agent back to look the calendar up.

    Args:
        question: What the user asked. Repeated because this message may open a
            fresh session, where "your last answer" means nothing.

    Returns:
        The text to send as the next message in the room's session.
    """
    return (
        "（系統檢查，不是使用者的訊息）你剛才沒有查行事曆就回答了，那個回答沒有送出去。"
        "先呼叫 list_meetings 重新查，再照查到的結果回答下面這則訊息。"
        "如果它不是在問會議、行程或會議室，直接回答就好。不要提到這次檢查。\n\n"
        f"使用者的訊息：{question}"
    )
