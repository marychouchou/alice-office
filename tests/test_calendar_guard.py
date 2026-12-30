"""Tests for catching calendar answers that were not looked up."""

from __future__ import annotations

import pytest

from alice_office_router.calendar_guard import is_unchecked_schedule, recheck_prompt


@pytest.mark.parametrize(
    "reply",
    [
        "你今天的會議安排如下：\n- **10:00–11:00** 平台系統會議（小 3）— Chris",
        "明天（12/31 週四）的會議安排：\n目前查不到任何會議行程。",
        "明天暫時沒有排定的會議。",
        "小會議室下午目前是空的。",
        "10:30-11:30 (RD) daily meeting",
    ],
)
def test_a_schedule_told_without_any_tool_is_caught(reply: str) -> None:
    assert is_unchecked_schedule(reply, 0)
    assert not is_unchecked_schedule(reply, 1)


@pytest.mark.parametrize(
    "reply",
    [
        "不客氣！有任何需要幫忙的地方（例如查行程、整理文件）隨時跟我說。",
        "今天是 2026 年 12 月 30 日，星期三。",
        "這家店的營業時間是 11:00-20:00。",
        "請問要訂哪一間會議室，幾點開始？",
    ],
)
def test_other_replies_without_tools_pass(reply: str) -> None:
    assert not is_unchecked_schedule(reply, 0)


def test_an_unknown_tool_count_is_not_treated_as_none_used() -> None:
    assert not is_unchecked_schedule("明天沒有會議", None)


def test_the_recheck_repeats_the_question_for_a_session_that_never_saw_it() -> None:
    assert recheck_prompt("那明天呢").endswith("那明天呢")
