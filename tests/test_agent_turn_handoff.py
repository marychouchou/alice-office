"""Tests for handoff summaries written ahead of a session rotation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from alice_office_router import (
    agent_turn,
    channels,  # noqa: F401  (enters the channels <-> core cycle safely)
)
from alice_office_router.config import Settings
from alice_office_router.hermes_client import AgentReply
from alice_office_router.session_hygiene import HANDOFF_PROMPT, reset_session

_ROOM = "line_room"
_LONG = AgentReply(text="回覆", prompt_tokens=300, api_calls=1)


class _Hermes:
    """Records each call and answers handoff requests separately from user turns."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.summaries: list[Callable[[], str]] = []
        self.release = asyncio.Event()
        self.release.set()

    async def __call__(
        self, _url: str, session_id: str, text: str, _key: str, **kw: object
    ) -> AgentReply:
        system = kw.get("system")
        self.calls.append((session_id, text, system if isinstance(system, str) else None))
        if text != HANDOFF_PROMPT:
            return _LONG
        await self.release.wait()
        return AgentReply(text=self.summaries.pop(0)() if self.summaries else "摘要")

    @property
    def handoffs(self) -> list[tuple[str, str, str | None]]:
        return [c for c in self.calls if c[1] == HANDOFF_PROMPT]


@pytest.fixture
def hermes() -> Iterator[_Hermes]:
    fake = _Hermes()
    agent_turn._handoffs.clear()
    with (
        patch("alice_office_router.agent_turn.get_or_create_container", return_value="http://h"),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=fake),
    ):
        yield fake
    agent_turn._handoffs.clear()


@pytest.fixture
def config(tmp_path: Path) -> Settings:
    return Settings(
        LINE_CHANNEL_SECRET="s",
        LINE_CHANNEL_ACCESS_TOKEN="t",
        HERMES_API_SERVER_KEY="k",
        DATA_DIR=tmp_path,
        SESSION_ROTATE_PROMPT_TOKENS=200,
    )


async def test_the_summary_is_written_before_the_next_message_arrives(
    hermes: _Hermes, config: Settings
) -> None:
    await agent_turn.ask_agent(_ROOM, "第一則", config, system="S")
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Under the turn's own system message, so the backend's prompt cache holds.
    assert hermes.handoffs == [(_ROOM, HANDOFF_PROMPT, "S")]

    turn = await agent_turn.ask_agent(_ROOM, "第二則", config, system="S")

    assert turn.rotated
    session_id, text, _system = hermes.calls[2]
    assert session_id == f"{_ROOM}#1"
    assert "摘要" in text and text.endswith("第二則")
    # Asked once for the first epoch; the second request is for the new one.
    assert [c[0] for c in hermes.handoffs][:1] == [_ROOM]
    assert [c[0] for c in hermes.handoffs].count(_ROOM) == 1


async def test_a_message_that_beats_the_summary_waits_for_that_same_one(
    hermes: _Hermes, config: Settings
) -> None:
    hermes.release.clear()
    await agent_turn.ask_agent(_ROOM, "第一則", config)
    second = asyncio.create_task(agent_turn.ask_agent(_ROOM, "第二則", config))
    await asyncio.sleep(0.02)
    assert not second.done()

    hermes.release.set()
    await second

    assert [c[0] for c in hermes.handoffs].count(_ROOM) == 1


def _fail() -> str:
    raise httpx.ConnectError("down")


@pytest.mark.parametrize("first", [_fail, lambda: "[SILENT]", lambda: 1 / 0])
async def test_an_unusable_prepared_summary_is_asked_for_again(
    hermes: _Hermes, config: Settings, first: Callable[[], str]
) -> None:
    hermes.summaries = [first, lambda: "第二次的摘要"]
    await agent_turn.ask_agent(_ROOM, "第一則", config)
    turn = await agent_turn.ask_agent(_ROOM, "第二則", config)

    assert turn.outcome == "replied"
    assert any("第二次的摘要" in text for _sid, text, _system in hermes.calls)


async def test_a_manual_reset_discards_the_prepared_summary(
    hermes: _Hermes, config: Settings
) -> None:
    await agent_turn.ask_agent(_ROOM, "第一則", config)
    reset_session(config, _ROOM)

    await agent_turn.ask_agent(_ROOM, "第二則", config)

    assert (f"{_ROOM}#1", "第二則", None) in hermes.calls


async def test_a_short_conversation_prepares_nothing(hermes: _Hermes, config: Settings) -> None:
    roomy = config.model_copy(update={"SESSION_ROTATE_PROMPT_TOKENS": 1000})

    await agent_turn.ask_agent(_ROOM, "第一則", roomy)
    await asyncio.sleep(0)

    assert not hermes.handoffs


async def test_shutdown_cancels_a_summary_in_progress(hermes: _Hermes, config: Settings) -> None:
    hermes.release.clear()
    await agent_turn.ask_agent(_ROOM, "第一則", config)
    _epoch, task = agent_turn._handoffs[_ROOM]

    agent_turn.cancel_handoffs()
    await asyncio.wait({task})

    assert task.cancelled()
