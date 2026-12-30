"""Tests for the per-turn date table and calendar-skill pointer."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from alice_office_router.turn_context import (
    CALENDAR_SKILL_HINT,
    annotate_message,
    build_turn_context,
)


def test_lists_this_week_and_next_week_with_full_years_across_new_year() -> None:
    """The week a user calls "next week" in late December is in another year."""
    text = build_turn_context(datetime(2026, 12, 28, 6, 0, tzinfo=UTC))

    assert "今天是 2026-12-28（週一）" in text
    assert "本週一＝2026-12-28、本週二＝2026-12-29" in text
    assert "下週一＝2027-01-04、下週二＝2027-01-05、下週三＝2027-01-06" in text
    assert "下週日＝2027-01-10" in text


def test_uses_the_taipei_day_not_the_utc_one() -> None:
    """16:30 UTC on Sunday is already Monday in Taipei, which also moves the week."""
    text = build_turn_context(datetime(2026, 12, 27, 16, 30, tzinfo=UTC))

    assert "今天是 2026-12-28（週一）" in text
    assert "本週一＝2026-12-28" in text


def test_sunday_belongs_to_the_week_that_is_ending() -> None:
    text = build_turn_context(datetime(2026, 12, 27, 4, 0, tzinfo=UTC))

    assert "本週一＝2026-12-21" in text
    assert "下週一＝2026-12-28" in text


def test_is_identical_all_day_so_the_prompt_prefix_stays_cached() -> None:
    morning = build_turn_context(datetime(2026, 12, 28, 0, 0, tzinfo=UTC))
    evening = build_turn_context(datetime(2026, 12, 28, 15, 59, tzinfo=UTC))

    assert morning == evening


def test_the_skill_it_points_at_exists_under_that_name() -> None:
    """The agent loads the skill by name, so the pointer and the file must agree."""
    skill = Path(__file__).parents[1] / "src/hermes/skill/alice/calendar-booking/SKILL.md"

    assert "skill_view(name='calendar-booking')" in CALENDAR_SKILL_HINT
    assert "\nname: calendar-booking\n" in skill.read_text(encoding="utf-8")


def test_tomorrow_is_spelled_out_across_a_year_boundary() -> None:
    text = build_turn_context(datetime(2026, 12, 31, 1, 0, tzinfo=UTC))

    assert "昨天＝2026-12-30（週三）、今天＝2026-12-31（週四）" in text
    assert "明天＝2027-01-01（週五）、後天＝2027-01-02（週六）" in text


def test_a_message_carries_the_taipei_time_it_was_sent_and_a_lookup_reminder() -> None:
    """17:05 UTC on Tuesday is already Wednesday for the user."""
    annotated = annotate_message("我今天有什麼會議", datetime(2026, 12, 29, 17, 5, tzinfo=UTC))

    assert annotated.startswith("[2026-12-30 週三 01:05] 我今天有什麼會議\n\n（系統附註：")
    assert "list_meetings" in annotated
