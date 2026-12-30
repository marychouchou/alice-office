from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import ValidationError

from alice_office_router.agent_turn import AGENT_FAILURE_NOTICE, AGENT_TIMEOUT_NOTICE
from alice_office_router.calendar_guard import UNVERIFIED_NOTE
from alice_office_router.channels.base import InboundMessage
from alice_office_router.config import Settings
from alice_office_router.hermes_client import AgentReply
from alice_office_router.session_hygiene import RESET_CONFIRMATION, SessionState, load_state

TEST_SECRET = "test_channel_secret"
TEST_TOKEN = "test_channel_access_token"

_NOTICE_MSG = "缺少 Drive 授權：https://example.com/oauth/start?user_id=room_aaa"


def _settings(**overrides: object) -> Settings:
    """Build a Settings instance with test credentials, allowing overrides.

    Args:
        **overrides: Field overrides applied on top of the test defaults.

    Returns:
        A Settings instance suitable for unit tests.
    """
    defaults: dict[str, object] = {
        "LINE_CHANNEL_SECRET": TEST_SECRET,
        "LINE_CHANNEL_ACCESS_TOKEN": TEST_TOKEN,
        "HERMES_API_SERVER_KEY": "test_api_server_key",
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def _seed_session(settings: Settings, room_key: str, state: SessionState) -> None:
    """Write a room's session.json directly, seeding a starting epoch/watermark."""
    path = settings.room_router_state_dir(room_key) / "session.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(state.model_dump_json(), encoding="utf-8")


def _recording_ask(
    responder: Callable[[str], AgentReply | Exception],
) -> tuple[Callable[..., object], list[SimpleNamespace]]:
    """Build an async ask_hermes_agent stand-in that records its calls.

    Args:
        responder: Maps a session_id to the AgentReply to return, or an
            Exception instance to raise for that session id.

    Returns:
        (fake_ask, calls) — patch agent_turn.ask_hermes_agent with fake_ask and read
        the recorded (session_id, text, system) tuples from calls afterwards.
    """
    calls: list[SimpleNamespace] = []

    async def _ask(
        base_url: str,
        session_id: str,
        text: str,
        api_key: str,
        *,
        idle_timeout_seconds: float,
        max_seconds: float,
        system: str | None = None,
    ) -> AgentReply:
        calls.append(SimpleNamespace(session_id=session_id, text=text, system=system))
        outcome = responder(session_id)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return _ask, calls


def _msg(text: str = "哈囉", room_key: str = "line_room_AAA") -> InboundMessage:
    """Build a channel-free InboundMessage for the tests.

    Args:
        text: The inbound plain text.
        room_key: The room key core routes on.

    Returns:
        An InboundMessage tagged with the "line" channel.
    """
    return InboundMessage(channel="line", room_key=room_key, text=text)


def _group_msg(
    text: str = "幫我排會議",
    *,
    addressed: bool = True,
    sender_id: str | None = "U1",
    sender_name: str | None = "王小明",
) -> InboundMessage:
    """Build a group InboundMessage (is_group=True) for the group-path tests.

    Args:
        text: The inbound plain text.
        addressed: Whether the message is directed at the bot.
        sender_id: The group speaker's native id.
        sender_name: The group speaker's resolved display name.

    Returns:
        A group InboundMessage tagged with the "line" channel.
    """
    return InboundMessage(
        channel="line",
        room_key="line_C1",
        text=text,
        is_group=True,
        addressed=addressed,
        sender_id=sender_id,
        sender_name=sender_name,
    )


# Also defined in tests/test_warmup.py (same fixture; keep in sync): two
# pipeline tests here assert that a turn no longer starts a warm-up.
_TURN_CONTEXT = "（今天的日期表）"
_STAMP = "［傳送時間］"


@pytest.fixture(autouse=True)
def _fixed_turn_context() -> Iterator[None]:
    """Pin the date table and message stamp, which would otherwise change with the clock."""
    with (
        patch("alice_office_router.core.build_turn_context", return_value=_TURN_CONTEXT),
        patch("alice_office_router.core.annotate_message", new=lambda text, _now: _STAMP + text),
    ):
        yield


@pytest.fixture
def warmups() -> Iterator[dict[str, asyncio.Task[None]]]:
    """Give each warm-up test a clean warm-up registry.

    Yields:
        warmup's `_warmups` dict, emptied before and after the test so an
        in-flight task from another test can never change the outcome.
    """
    from alice_office_router.warmup import _warmups

    _warmups.clear()
    yield _warmups
    _warmups.clear()


# ---------------------------------------------------------------------------
# process_inbound — normal flow
# ---------------------------------------------------------------------------


async def test_ok_status_returns_only_agent_reply(tmp_path: Path) -> None:
    """An "ok" gate result resolves the container, asks the agent, and returns its reply."""
    from alice_office_router.core import process_inbound
    from alice_office_router.group_context import DIRECT_SYSTEM_PROMPT

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ) as mock_get_container,
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="哈囉，我是 Hermes")),
        ) as mock_ask,
    ):
        texts = (await process_inbound(_msg(), settings)).texts

    mock_get_container.assert_called_once_with("line_room_AAA", settings)
    # Epoch 0 (fresh room, no rotation) sends the bare room_key and no handoff.
    # Every 1:1 turn carries DIRECT_SYSTEM_PROMPT, the deployment-level reply-
    # shape instruction (LINE-sized answers, big jobs delivered in chunks).
    mock_ask.assert_awaited_once_with(
        "http://hermes_line_room_AAA:8642",
        "line_room_AAA",
        f"{_STAMP}哈囉",
        "test_api_server_key",
        idle_timeout_seconds=120.0,
        max_seconds=3600.0,
        system=f"{DIRECT_SYSTEM_PROMPT}\n\n{_TURN_CONTEXT}",
    )
    assert texts == ["哈囉，我是 Hermes"]
    # Epoch 0 stays 0 with no trigger — backward compatible with existing sessions.
    assert load_state(settings, "line_room_AAA").epoch == 0


@pytest.mark.parametrize(
    ("second", "delivered"),
    [
        (AgentReply(text="今天有一場 daily meeting", tool_calls=1), "今天有一場 daily meeting"),
        (AgentReply(text="今天沒有會議", tool_calls=0), f"今天沒有會議\n\n{UNVERIFIED_NOTE}"),
    ],
)
async def test_a_schedule_given_without_looking_is_asked_again_not_delivered(
    tmp_path: Path, second: AgentReply, delivered: str
) -> None:
    """Yesterday's schedule was once delivered as today's, with no tool used."""
    from alice_office_router.core import process_inbound

    stale = AgentReply(text="今天的會議：10:00–11:00 平台系統會議", tool_calls=0)
    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=[stale, second]),
        ) as mock_ask,
    ):
        result = await process_inbound(_msg("我今天有什麼會議"), _settings(DATA_DIR=tmp_path))

    assert result.texts == [delivered]
    assert mock_ask.await_count == 2
    assert "我今天有什麼會議" in mock_ask.await_args_list[1].args[2]


async def test_outbox_marker_in_a_reply_becomes_a_download_url(tmp_path: Path) -> None:
    """A reply carrying outbox://<token> leaves core as a real, user-clickable URL."""
    from alice_office_router.core import process_inbound

    room_key = "line_room_AAA"
    token = "Qm3fZ9xL-aB7cD1eF4gH6iJ8kL0mN2oP5qR7sT9uV1w"
    outbox = tmp_path / room_key / "outbox" / token
    outbox.mkdir(parents=True)
    (outbox / "report.pdf").write_bytes(b"%PDF-1.4 hi")
    settings = _settings(DATA_DIR=tmp_path, PUBLIC_BASE_URL="https://router.example.com")

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text=f"做好了：\noutbox://{token}")),
        ),
    ):
        texts = (await process_inbound(_msg(), settings)).texts

    assert texts == [f"做好了：\nhttps://router.example.com/files/{room_key}/{token}"]
    # The bytes now live outside the room's own mount, and the agent's copy is gone.
    assert (tmp_path / "_files" / room_key / token / "report.pdf").read_bytes() == b"%PDF-1.4 hi"
    assert not outbox.exists()


# ---------------------------------------------------------------------------
# process_inbound — Google OAuth gate
# ---------------------------------------------------------------------------


async def test_token_symlink_is_swapped_to_the_speaker_before_the_gate(tmp_path: Path) -> None:
    """Every turn repoints the room's tokens.json at the speaker, before anything reads it.

    Both the gate and the agent's Google MCPs read whatever tokens.json
    points at, so the swap has to be the first thing the turn does — and it
    has to name the speaker, not the room, in a group.
    """
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    order: list[str] = []

    with (
        patch("alice_office_router.core.select_member_tokens") as mock_select,
        patch("alice_office_router.core.check_google_authorization") as mock_gate,
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="好")),
        ),
    ):
        mock_select.side_effect = lambda *args: order.append("select")
        mock_gate.side_effect = lambda *args: (order.append("gate"), ("ok", None))[1]
        await process_inbound(_group_msg(sender_id="U_SPEAKER"), settings)

    mock_select.assert_called_once_with(settings, "line_C1", "u_speaker")
    assert order == ["select", "gate"]


async def test_the_speaker_s_token_is_refreshed_before_the_gate_reads_it(tmp_path: Path) -> None:
    """A refresh token Google has revoked must already show up in this turn's gate verdict."""
    from alice_office_router.core import process_inbound

    order: list[str] = []

    async def _refresh(_config: Settings, room_id: str, member_key: str | None) -> None:
        order.append(f"refresh {room_id} {member_key}")

    def _gate(*_args: object) -> tuple[str, None]:
        order.append("gate")
        return ("ok", None)

    with (
        patch("alice_office_router.core.select_member_tokens", return_value=False),
        patch("alice_office_router.core.refresh_member_token", new=_refresh),
        patch("alice_office_router.core.check_google_authorization", side_effect=_gate),
        patch("alice_office_router.agent_turn.get_or_create_container", return_value="http://h"),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="好")),
        ),
    ):
        await process_inbound(_group_msg(sender_id="U1"), _settings(DATA_DIR=tmp_path))

    assert order == ["refresh line_C1 u1", "gate"]


async def test_a_real_symlink_swap_nudges_the_container_s_google_mount(tmp_path: Path) -> None:
    """Docker Desktop leaves the replaced symlink at EINVAL until the mount is opendir()ed.

    The nudge has to sit between the swap and the agent turn — both still
    under the room lock — or the Google MCPs read the stale handle.
    """
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    order: list[str] = []

    def _record_agent(*args: object, **kwargs: object) -> AgentReply:
        order.append("agent")
        return AgentReply(text="好")

    with (
        patch("alice_office_router.core.select_member_tokens", return_value=True),
        patch("alice_office_router.core.refresh_google_mount") as mock_refresh,
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=AsyncMock()) as mock_ask,
    ):
        mock_refresh.side_effect = lambda *args: order.append("refresh")
        mock_ask.side_effect = _record_agent
        await process_inbound(_group_msg(sender_id="U_SPEAKER"), settings)

    mock_refresh.assert_called_once_with("line_C1")
    assert order == ["refresh", "agent"]


async def test_no_symlink_change_means_no_container_exec(tmp_path: Path) -> None:
    """The 1:1 steady state repoints nothing, so it must not pay a docker exec per message."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.select_member_tokens", return_value=False),
        patch("alice_office_router.core.refresh_google_mount") as mock_refresh,
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="好")),
        ),
    ):
        await process_inbound(_msg(), settings)

    mock_refresh.assert_not_called()


async def test_token_symlink_swap_for_a_direct_room_uses_the_room_key(tmp_path: Path) -> None:
    """A 1:1 room's member is the room itself, so it swaps to the same file every turn."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.select_member_tokens") as mock_select,
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="好")),
        ),
    ):
        await process_inbound(_msg(), settings)

    mock_select.assert_called_once_with(settings, "line_room_AAA", "line_room_aaa")


async def test_a_speaker_without_a_google_token_still_reaches_the_agent(
    tmp_path: Path, warmups: dict[str, asyncio.Task[None]]
) -> None:
    """The gate stopped blocking on 2026-09-18: an unauthorized room gets a real answer.

    Deliberately runs the real `check_google_authorization` (Google fully
    configured, no token anywhere) rather than a patched one — the point of
    the test is that this combination no longer short-circuits the turn.
    """
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path, PUBLIC_BASE_URL="https://router.example.com")
    settings.google_web_creds_path.parent.mkdir(parents=True, exist_ok=True)
    settings.google_web_creds_path.write_text("{}", encoding="utf-8")

    with (
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ) as mock_get_container,
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="今天是 9 月 18 日")),
        ) as mock_ask,
    ):
        result = await process_inbound(_msg("今天幾號"), settings)

    mock_get_container.assert_called_once_with("line_room_AAA", settings)
    mock_ask.assert_awaited_once()
    assert result.texts == ["今天是 9 月 18 日"]
    assert result.envelope.outcome == "replied"
    # The gate noticed the missing token and said so to the agent, not the room;
    # the agent answered without Google, so that is what the envelope keeps.
    assert result.envelope.gate_status == "unauthorized"
    # No warm-up is triggered any more: the turn itself resolved the container.
    assert warmups == {}


async def test_auth_marker_in_a_reply_becomes_the_speaker_s_authorization_link(
    tmp_path: Path,
) -> None:
    """A Google tool that reported "no token" ends as a clickable link, not a placeholder."""
    from alice_office_router.auth_links import AUTH_MARKER
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path, PUBLIC_BASE_URL="https://router.example.com")
    settings.google_web_creds_path.parent.mkdir(parents=True, exist_ok=True)
    settings.google_web_creds_path.write_text("{}", encoding="utf-8")

    with (
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text=f"要看你的行事曆，先授權：\n{AUTH_MARKER}")),
        ),
    ):
        result = await process_inbound(_msg("明天有什麼會"), settings)

    assert result.texts == [
        "要看你的行事曆，先授權：\n請點此連結 Google 帳號（只會連結你自己的帳號）：\n"
        "https://router.example.com/oauth/start"
        "?user_id=line_room_AAA&member=line_room_aaa"
    ]
    # The issued link outranks the gate's own "unauthorized" in the turn envelope.
    assert result.envelope.gate_status == "auth_link"
    # The question is parked for the resume step to re-run after authorization.
    assert settings.room_pending_auth_path("line_room_AAA", "line_room_aaa").exists()


async def test_an_unidentified_group_speaker_still_reaches_the_agent(tmp_path: Path) -> None:
    """A group speaker LINE won't name has no token by definition — and is not gated for it."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path, PUBLIC_BASE_URL="https://router.example.com")
    settings.google_web_creds_path.parent.mkdir(parents=True, exist_ok=True)
    settings.google_web_creds_path.write_text("{}", encoding="utf-8")

    with (
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="好的")),
        ) as mock_ask,
    ):
        result = await process_inbound(_group_msg(sender_id=None, sender_name=None), settings)

    mock_ask.assert_awaited_once()
    assert result.texts == ["好的"]
    assert result.envelope.gate_status == "ok"


async def test_an_unauthorized_speaker_s_turn_warns_the_agent_in_its_system_prompt(
    tmp_path: Path,
) -> None:
    """A speaker with no token is announced to the agent, not left to a tool failure.

    The marker rule alone only fires once a Google tool has failed, and the
    third-party calendar MCP's credential error has been seen to read as
    something else entirely — so the router says it up front instead.
    """
    from alice_office_router.core import process_inbound
    from alice_office_router.group_context import DIRECT_SYSTEM_PROMPT, GOOGLE_AUTH_MISSING_HINT

    settings = _settings(DATA_DIR=tmp_path)
    fake_ask, calls = _recording_ask(lambda _session: AgentReply(text="好"))

    with (
        patch(
            "alice_office_router.core.check_google_authorization",
            return_value=("unauthorized", None),
        ),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=fake_ask),
    ):
        result = await process_inbound(_msg("明天有什麼會"), settings)

    assert calls[0].system == (
        f"{DIRECT_SYSTEM_PROMPT}\n\n{_TURN_CONTEXT}\n\n{GOOGLE_AUTH_MISSING_HINT}"
    )
    # Nothing is blocked and nothing extra is pushed to the room.
    assert result.texts == ["好"]
    # The agent answered without needing Google, so the gate's own verdict stands.
    assert result.envelope.gate_status == "unauthorized"


async def test_an_unauthorized_group_speaker_s_turn_warns_the_agent_too(tmp_path: Path) -> None:
    """The hint rides on the group prompt as well, not only the 1:1 one."""
    from alice_office_router.core import process_inbound
    from alice_office_router.group_context import GOOGLE_AUTH_MISSING_HINT, GROUP_SYSTEM_PROMPT

    settings = _settings(DATA_DIR=tmp_path)
    fake_ask, calls = _recording_ask(lambda _session: AgentReply(text="好"))

    with (
        patch(
            "alice_office_router.core.check_google_authorization",
            return_value=("unauthorized", None),
        ),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=fake_ask),
    ):
        await process_inbound(_group_msg("幫我看行事曆"), settings)

    assert calls[0].system == (
        f"{GROUP_SYSTEM_PROMPT}\n\n{_TURN_CONTEXT}\n\n{GOOGLE_AUTH_MISSING_HINT}"
    )


async def test_an_authorized_speaker_s_turn_carries_no_auth_hint(tmp_path: Path) -> None:
    """The ordinary turn's system prompt is untouched — the hint is not a standing rule."""
    from alice_office_router.core import process_inbound
    from alice_office_router.group_context import DIRECT_SYSTEM_PROMPT

    settings = _settings(DATA_DIR=tmp_path)
    fake_ask, calls = _recording_ask(lambda _session: AgentReply(text="好"))

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=fake_ask),
    ):
        await process_inbound(_msg("今天幾號"), settings)

    assert calls[0].system == f"{DIRECT_SYSTEM_PROMPT}\n\n{_TURN_CONTEXT}"


async def test_an_unauthorized_turn_that_emits_the_marker_is_recorded_as_auth_link(
    tmp_path: Path,
) -> None:
    """The agent took the hint: the issued link overwrites "unauthorized" in the envelope."""
    from alice_office_router.auth_links import AUTH_MARKER
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path, PUBLIC_BASE_URL="https://router.example.com")
    settings.google_web_creds_path.parent.mkdir(parents=True, exist_ok=True)
    settings.google_web_creds_path.write_text("{}", encoding="utf-8")

    with (
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text=f"需要看行事曆：\n{AUTH_MARKER}")),
        ),
    ):
        result = await process_inbound(_msg("明天有什麼會"), settings)

    assert result.envelope.gate_status == "auth_link"


async def test_notice_returns_notice_then_agent_reply(tmp_path: Path) -> None:
    """A "notice" gate result returns the notice followed by the agent reply."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch(
            "alice_office_router.core.check_google_authorization",
            return_value=("notice", _NOTICE_MSG),
        ),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ) as mock_get_container,
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="哈囉，我是 Hermes")),
        ),
    ):
        texts = (await process_inbound(_msg(), settings)).texts

    mock_get_container.assert_called_once_with("line_room_AAA", settings)
    assert len(texts) == 2
    assert "oauth/start" in texts[0]
    assert texts[1] == "哈囉，我是 Hermes"


# ---------------------------------------------------------------------------
# process_inbound — downstream failure handling
# ---------------------------------------------------------------------------


async def test_agent_error_returns_the_failure_notice(tmp_path: Path) -> None:
    """A Hermes agent failure is swallowed, but the room still gets a fixed notice."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=ValueError("boom")),
        ),
    ):
        texts = (await process_inbound(_msg(), settings)).texts

    assert texts == [AGENT_FAILURE_NOTICE]


async def test_container_error_returns_the_failure_notice_and_skips_agent() -> None:
    """A container failure is swallowed, the agent is never asked, the room is told."""
    from alice_office_router.core import process_inbound

    settings = _settings()

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            side_effect=RuntimeError("boom"),
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=AsyncMock()) as mock_ask,
    ):
        texts = (await process_inbound(_msg(), settings)).texts

    mock_ask.assert_not_awaited()
    assert texts == [AGENT_FAILURE_NOTICE]


async def test_notice_kept_when_agent_fails(tmp_path: Path) -> None:
    """When the agent fails after a notice, the notice still rides ahead of the failure text."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch(
            "alice_office_router.core.check_google_authorization",
            return_value=("notice", _NOTICE_MSG),
        ),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=ValueError("boom")),
        ),
    ):
        texts = (await process_inbound(_msg(), settings)).texts

    assert len(texts) == 2
    assert "Drive" in texts[0]
    assert texts[1] == AGENT_FAILURE_NOTICE


# ---------------------------------------------------------------------------
# process_inbound — group path
# ---------------------------------------------------------------------------


async def test_unaddressed_group_message_is_observed_and_short_circuits() -> None:
    """An unaddressed group message records observed context and skips gate + agent."""
    from alice_office_router.core import process_inbound

    settings = _settings()

    with (
        patch("alice_office_router.core.record_observed") as mock_record,
        patch("alice_office_router.core.check_google_authorization") as mock_gate,
        patch("alice_office_router.agent_turn.get_or_create_container") as mock_container,
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=AsyncMock()) as mock_ask,
    ):
        texts = (
            await process_inbound(_group_msg("userA 跟 userB 問早", addressed=False), settings)
        ).texts

    assert texts == []
    mock_record.assert_called_once_with(settings, "line_C1", "U1", "王小明", "userA 跟 userB 問早")
    # Before the OAuth gate: the observe short-circuit never touches it.
    mock_gate.assert_not_called()
    mock_container.assert_not_called()
    mock_ask.assert_not_awaited()


async def test_addressed_group_builds_tagged_prompt_under_system_message(tmp_path: Path) -> None:
    """An addressed group message asks the agent with the tagged prompt + group system message."""
    from alice_office_router.core import process_inbound
    from alice_office_router.group_context import GROUP_SYSTEM_PROMPT, ObservedMessage

    settings = _settings(DATA_DIR=tmp_path)
    observed = [ObservedMessage(ts=1.0, sender_id="U2", sender_name="李小華", text="早")]

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch("alice_office_router.core.peek_observed", return_value=observed),
        patch("alice_office_router.core.clear_observed") as mock_clear,
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="好的，已安排")),
        ) as mock_ask,
    ):
        texts = (await process_inbound(_group_msg(), settings)).texts

    assert texts == ["好的，已安排"]
    # Clears exactly the peeked records, not the whole file, so anything
    # observed during the agent call survives (see clear_observed).
    mock_clear.assert_called_once_with(settings, "line_C1", observed)
    prompt = mock_ask.call_args.args[2]
    assert prompt.startswith(_STAMP)
    assert "[李小華|U2] 早" in prompt
    assert "[王小明|U1] 幫我排會議" in prompt
    assert "[背景結束]" in prompt
    assert mock_ask.call_args.kwargs["system"] == f"{GROUP_SYSTEM_PROMPT}\n\n{_TURN_CONTEXT}"


async def test_group_agent_failure_keeps_buffer(tmp_path: Path) -> None:
    """A failed group call delivers the notice yet keeps the observed buffer for a retry."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch("alice_office_router.core.peek_observed", return_value=[]),
        patch("alice_office_router.core.clear_observed") as mock_clear,
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=ValueError("boom")),
        ),
    ):
        texts = (await process_inbound(_group_msg(), settings)).texts

    assert texts == [AGENT_FAILURE_NOTICE]
    mock_clear.assert_not_called()


async def test_group_agent_failure_notifies_without_dropping_real_observed_background(
    tmp_path: Path,
) -> None:
    """Against the real buffer: the room is told, and the background survives untouched."""
    from alice_office_router.core import process_inbound
    from alice_office_router.group_context import peek_observed, record_observed

    settings = _settings(DATA_DIR=tmp_path)
    record_observed(settings, "line_C1", "U2", "李小華", "早安")

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=ValueError("boom")),
        ),
    ):
        result = await process_inbound(_group_msg(), settings)

    assert result.texts == [AGENT_FAILURE_NOTICE]
    assert result.envelope.outcome == "agent_failed"
    # The notice must not be mistaken for an answer: nothing was folded in, so
    # the background is still owed to the next successful turn.
    observed = peek_observed(settings, "line_C1")
    assert [record.text for record in observed] == ["早安"]


async def test_group_silence_token_is_dropped_but_buffer_cleared(tmp_path: Path) -> None:
    """A silence-token reply is never delivered, yet the buffer is cleared (agent answered)."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch("alice_office_router.core.peek_observed", return_value=[]),
        patch("alice_office_router.core.clear_observed") as mock_clear,
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="NO_REPLY")),
        ),
    ):
        texts = (await process_inbound(_group_msg(), settings)).texts

    assert texts == []
    mock_clear.assert_called_once_with(settings, "line_C1", [])


# ---------------------------------------------------------------------------
# process_inbound — manual reset command
# ---------------------------------------------------------------------------


async def test_reset_command_confirms_rotates_and_skips_agent(tmp_path: Path) -> None:
    """A "/new" rotates the epoch and returns only the confirmation — no gate/agent."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    _seed_session(settings, "line_room_AAA", SessionState(epoch=1))

    with (
        patch("alice_office_router.core.check_google_authorization") as mock_gate,
        patch("alice_office_router.agent_turn.get_or_create_container") as mock_container,
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=AsyncMock()) as mock_ask,
    ):
        texts = (await process_inbound(_msg("/new"), settings)).texts

    assert texts == [RESET_CONFIRMATION]
    mock_gate.assert_not_called()
    mock_container.assert_not_called()
    mock_ask.assert_not_awaited()
    assert load_state(settings, "line_room_AAA").epoch == 2


async def test_group_reset_clears_observed_buffer(tmp_path: Path) -> None:
    """A group reset command also drops the observed background buffer."""
    from alice_office_router.core import process_inbound
    from alice_office_router.group_context import peek_observed, record_observed

    settings = _settings(DATA_DIR=tmp_path)
    record_observed(settings, "line_C1", "U2", "李小華", "早安")

    with (
        patch("alice_office_router.core.check_google_authorization") as mock_gate,
        patch("alice_office_router.agent_turn.get_or_create_container") as mock_container,
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=AsyncMock()) as mock_ask,
    ):
        texts = (await process_inbound(_group_msg("/new"), settings)).texts

    assert texts == [RESET_CONFIRMATION]
    assert peek_observed(settings, "line_C1") == []
    mock_gate.assert_not_called()
    mock_container.assert_not_called()
    mock_ask.assert_not_awaited()


# ---------------------------------------------------------------------------
# process_inbound — automatic rotation (idle / handoff)
# ---------------------------------------------------------------------------


async def test_idle_rotation_generates_handoff_then_injects_into_new_epoch(
    tmp_path: Path,
) -> None:
    """An idle room asks the OLD session for a handoff, then injects it into the NEW one."""
    from alice_office_router.core import process_inbound
    from alice_office_router.session_hygiene import HANDOFF_PROMPT

    settings = _settings(DATA_DIR=tmp_path, SESSION_IDLE_RESET_MINUTES=1440)
    _seed_session(
        settings,
        "line_room_AAA",
        SessionState(epoch=1, last_activity_ts=time.time() - 3 * 24 * 60 * 60),
    )
    replies = {
        "line_room_AAA#1": AgentReply(text="交接：未完成的是報價單"),
        "line_room_AAA#2": AgentReply(text="新回覆"),
    }
    fake_ask, calls = _recording_ask(lambda session_id: replies[session_id])

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=fake_ask),
    ):
        texts = (await process_inbound(_msg("今天的進度"), settings)).texts

    assert texts == ["新回覆"]
    # The retired session (#1) received the handoff prompt verbatim (the epoch
    # was already bumped by begin_turn before the summary request went out).
    handoff_call = next(c for c in calls if c.session_id == "line_room_AAA#1")
    assert handoff_call.text == HANDOFF_PROMPT
    # New session (#2) got the delimited handoff block prepended to the user text.
    new_call = next(c for c in calls if c.session_id == "line_room_AAA#2")
    assert "交接：未完成的是報價單" in new_call.text
    assert "今天的進度" in new_call.text
    assert new_call.text.startswith("[以下是上一段對話的交接摘要")
    assert load_state(settings, "line_room_AAA").epoch == 2


async def test_handoff_failure_still_rotates_clean_slate(tmp_path: Path) -> None:
    """A failed handoff summary logs and rotates anyway with plain (un-prefixed) text."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path, SESSION_IDLE_RESET_MINUTES=1440)
    _seed_session(
        settings,
        "line_room_AAA",
        SessionState(epoch=1, last_activity_ts=time.time() - 3 * 24 * 60 * 60),
    )

    def responder(session_id: str) -> AgentReply | Exception:
        if session_id == "line_room_AAA#1":
            return ValueError("summary boom")
        return AgentReply(text="新回覆")

    fake_ask, calls = _recording_ask(responder)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=fake_ask),
    ):
        texts = (await process_inbound(_msg("今天的進度"), settings)).texts

    assert texts == ["新回覆"]
    assert load_state(settings, "line_room_AAA").epoch == 2
    # No summary => the new epoch's first message is the plain user text.
    new_call = next(c for c in calls if c.session_id == "line_room_AAA#2")
    assert new_call.text == f"{_STAMP}今天的進度"
    assert "交接摘要" not in new_call.text


async def test_group_idle_rotation_wraps_tagged_prompt(tmp_path: Path) -> None:
    """The group path shares rotation: the handoff wraps the group-tagged prompt."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path, SESSION_IDLE_RESET_MINUTES=1440)
    _seed_session(
        settings, "line_C1", SessionState(epoch=1, last_activity_ts=time.time() - 3 * 24 * 60 * 60)
    )
    replies = {
        "line_C1#1": AgentReply(text="交接摘要內容"),
        "line_C1#2": AgentReply(text="好的，已安排"),
    }
    fake_ask, calls = _recording_ask(lambda session_id: replies[session_id])

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch("alice_office_router.core.peek_observed", return_value=[]),
        patch("alice_office_router.core.clear_observed"),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=fake_ask),
    ):
        texts = (await process_inbound(_group_msg(), settings)).texts

    assert texts == ["好的，已安排"]
    new_call = next(c for c in calls if c.session_id == "line_C1#2")
    # Handoff block on top, then the group-tagged trigger line inside it.
    assert new_call.text.startswith("[以下是上一段對話的交接摘要")
    assert "[王小明|U1] 幫我排會議" in new_call.text
    assert new_call.system is not None  # still under the group system message


async def test_successful_turn_records_token_watermark(tmp_path: Path) -> None:
    """A successful turn writes back the reported prompt_tokens for the next idle/token check."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="回覆", prompt_tokens=4321)),
        ),
    ):
        await process_inbound(_msg(), settings)

    state = load_state(settings, "line_room_AAA")
    assert state.last_context_tokens == 4321
    assert state.epoch == 0


# ---------------------------------------------------------------------------
# process_inbound — the turn envelope (docs/logging-design.md §5.7)
# ---------------------------------------------------------------------------


async def test_envelope_outcome_replied_carries_session_and_latency(tmp_path: Path) -> None:
    """A normal turn records the exact session id sent, the latency and the tokens."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    _seed_session(settings, "line_room_AAA", SessionState(epoch=3))

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="回覆", prompt_tokens=27000)),
        ),
    ):
        result = await process_inbound(_msg(), settings)

    envelope = result.envelope
    assert envelope.outcome == "replied"
    assert envelope.session_id == "line_room_AAA#3"
    assert envelope.gate_status == "ok"
    assert envelope.prompt_tokens == 27000
    assert envelope.rotated is False
    assert envelope.agent_duration_ms is not None
    # A replied turn's text is already in state.db; never duplicated here.
    assert envelope.inbound_text is None
    # delivered belongs to the adapter, which has not run yet.
    assert envelope.delivered is None
    assert envelope.channel == "line"
    assert envelope.room_key == "line_room_AAA"


async def test_envelope_carries_the_reply_call_counts(tmp_path: Path) -> None:
    """tool_calls/api_calls flow AgentReply -> AgentTurn -> RouteResult -> envelope untouched."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(
                return_value=AgentReply(text="回覆", tool_calls=11, api_calls=14),
            ),
        ),
    ):
        result = await process_inbound(_msg(), settings)

    assert result.envelope.tool_calls == 11
    assert result.envelope.api_calls == 14


async def test_envelope_outcome_observed_keeps_the_text(tmp_path: Path) -> None:
    """An unaddressed group message exists nowhere else, so the envelope keeps its text."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    result = await process_inbound(_group_msg("大家早", addressed=False), settings)

    envelope = result.envelope
    assert envelope.outcome == "observed"
    assert envelope.inbound_text == "大家早"
    assert envelope.is_group is True
    assert envelope.addressed is False
    assert envelope.sender_id == "U1"
    assert envelope.sender_name == "王小明"
    assert envelope.session_id is None
    assert envelope.gate_status is None


async def test_envelope_outcome_reset(tmp_path: Path) -> None:
    """A manual reset never reaches the agent, so it only exists in the envelope."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with patch("alice_office_router.core.check_google_authorization") as mock_gate:
        result = await process_inbound(_msg("/new"), settings)

    mock_gate.assert_not_called()
    assert result.texts == [RESET_CONFIRMATION]
    assert result.envelope.outcome == "reset"
    assert result.envelope.inbound_text == "/new"
    assert result.envelope.gate_status is None


async def test_envelope_records_the_gate_status_of_a_normal_turn(tmp_path: Path) -> None:
    """The gate's verdict rides every envelope, so a room's turns stay queryable by it."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="好")),
        ),
    ):
        result = await process_inbound(_msg("幫我看 Drive"), settings)

    assert result.envelope.outcome == "replied"
    assert result.envelope.gate_status == "ok"
    # A replied turn's text is already in state.db; the envelope must not copy it.
    assert result.envelope.inbound_text is None
    assert result.envelope.session_id == "line_room_AAA"


async def test_envelope_outcome_agent_failed_records_the_error(tmp_path: Path) -> None:
    """A failed agent call records the session it failed under and why."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=ValueError("boom")),
        ),
    ):
        result = await process_inbound(_msg(), settings)

    envelope = result.envelope
    assert envelope.outcome == "agent_failed"
    assert envelope.error is not None and "boom" in envelope.error
    assert envelope.session_id == "line_room_AAA"
    assert envelope.agent_duration_ms is not None
    # A non-timeout failure is generic to the room; the detail stays in `error`.
    assert result.texts == [AGENT_FAILURE_NOTICE]


async def test_envelope_outcome_agent_failed_when_the_container_is_unreachable() -> None:
    """A container failure never gets a session id — the call never went out."""
    from alice_office_router.core import process_inbound

    settings = _settings()

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            side_effect=RuntimeError("no docker"),
        ),
    ):
        result = await process_inbound(_msg(), settings)

    envelope = result.envelope
    assert envelope.outcome == "agent_failed"
    assert envelope.error is not None and envelope.error.startswith("container:")
    assert envelope.session_id is None
    assert envelope.agent_duration_ms is None
    assert result.texts == [AGENT_FAILURE_NOTICE]


async def test_envelope_outcome_silence(tmp_path: Path) -> None:
    """A deliberate group silence is distinguishable from a failure."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch("alice_office_router.core.peek_observed", return_value=[]),
        patch("alice_office_router.core.clear_observed"),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_C1:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="NO_REPLY")),
        ),
    ):
        result = await process_inbound(_group_msg(), settings)

    assert result.texts == []
    assert result.envelope.outcome == "silence"
    assert result.envelope.error is None
    assert result.envelope.session_id == "line_C1"
    # The message DID reach Hermes, which recorded it — the envelope must not
    # keep a second copy of the text (conversation_store.UNRECORDED_OUTCOMES).
    assert result.envelope.inbound_text is None


async def test_timeout_error_names_the_exception_type_not_its_empty_message(
    tmp_path: Path,
) -> None:
    """httpx timeouts stringify to "" — the error field must still say something."""
    import httpx

    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=httpx.ReadTimeout("")),
        ),
    ):
        result = await process_inbound(_msg(), settings)

    assert result.envelope.error == "agent: ReadTimeout"
    # A timeout gets its own wording: the agent keeps going, so asking again is cheap.
    assert result.texts == [AGENT_TIMEOUT_NOTICE]


async def test_ceiling_timeout_error_gets_the_timeout_notice(tmp_path: Path) -> None:
    """The absolute ceiling raises TimeoutError, not an httpx error — same notice."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=TimeoutError()),
        ),
    ):
        result = await process_inbound(_msg(), settings)

    assert result.envelope.error == "agent: TimeoutError"
    assert result.envelope.outcome == "agent_failed"
    assert result.texts == [AGENT_TIMEOUT_NOTICE]


async def test_agent_reported_failure_gets_the_generic_failure_notice(tmp_path: Path) -> None:
    """A Hermes-reported failed turn is not a timeout: generic notice, reason logged."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(side_effect=ValueError("Hermes agent failed: tool crashed")),
        ),
    ):
        result = await process_inbound(_msg(), settings)

    assert result.envelope.error == "agent: ValueError: Hermes agent failed: tool crashed"
    assert result.texts == [AGENT_FAILURE_NOTICE]


async def test_validation_error_never_carries_the_rejected_input(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """pydantic embeds the value it refused — here, the agent's reply text."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    # AgentReply.text is a str, so an int fails validation and the reply text
    # this stands in for would otherwise be quoted into the exception's str().
    with pytest.raises(ValidationError) as excinfo:
        AgentReply(text={"leaked": "s3cret-reply-text"})  # type: ignore[arg-type]
    failure = excinfo.value

    with (
        caplog.at_level(logging.ERROR),
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent", new=AsyncMock(side_effect=failure)
        ),
    ):
        result = await process_inbound(_msg(), settings)

    error = result.envelope.error
    assert error is not None
    assert error.startswith("agent: ValidationError")
    assert "text" in error
    assert "s3cret-reply-text" not in error
    assert not any("s3cret-reply-text" in record.getMessage() for record in caplog.records)


async def test_envelope_records_rotation_and_request_context(tmp_path: Path) -> None:
    """A rotating turn flags it, and the envelope inherits the bound request/event ids."""
    from structlog.contextvars import bound_contextvars

    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path, SESSION_IDLE_RESET_MINUTES=1440)
    _seed_session(
        settings,
        "line_room_AAA",
        SessionState(epoch=1, last_activity_ts=time.time() - 3 * 24 * 60 * 60),
    )
    fake_ask, _ = _recording_ask(lambda session_id: AgentReply(text="新回覆"))

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=fake_ask),
        bound_contextvars(request_id="req-1", event_id="evt-1"),
    ):
        result = await process_inbound(_msg("今天的進度"), settings)

    envelope = result.envelope
    assert envelope.rotated is True
    assert envelope.session_id == "line_room_AAA#2"
    assert envelope.request_id == "req-1"
    assert envelope.event_id == "evt-1"


async def test_envelope_has_no_request_context_outside_a_request(tmp_path: Path) -> None:
    """Outside an HTTP request the ids are simply absent, not an error."""
    from structlog.contextvars import clear_contextvars

    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    clear_contextvars()

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch(
            "alice_office_router.agent_turn.ask_hermes_agent",
            new=AsyncMock(return_value=AgentReply(text="回覆")),
        ),
    ):
        result = await process_inbound(_msg(), settings)

    assert result.envelope.request_id is None
    assert result.envelope.event_id is None


# ---------------------------------------------------------------------------
# process_inbound — one agent turn at a time per room
# ---------------------------------------------------------------------------


@pytest.fixture
def room_locks() -> Iterator[dict[str, asyncio.Lock]]:
    """Give each serialization test a clean per-room lock registry.

    Yields:
        core's `_room_locks` dict, emptied before and after the test so a lock
        left over from another test can never change the outcome.
    """
    from alice_office_router.core import _room_locks

    _room_locks.clear()
    yield _room_locks
    _room_locks.clear()


async def test_same_room_turns_run_one_at_a_time(
    tmp_path: Path, room_locks: dict[str, asyncio.Lock]
) -> None:
    """A second message for the same room waits for the first turn, then runs in order."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    trace: list[str] = []

    async def _ask(
        base_url: str,
        session_id: str,
        text: str,
        api_key: str,
        *,
        idle_timeout_seconds: float,
        max_seconds: float,
        system: str | None = None,
    ) -> AgentReply:
        text = text.removeprefix(_STAMP)
        trace.append(f"enter:{text}")
        if text == "第一則":
            first_entered.set()
            await release_first.wait()
        trace.append(f"exit:{text}")
        return AgentReply(text=f"回覆 {text}")

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_line_room_AAA:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=_ask),
        patch("alice_office_router.core.struct_logger", new=Mock()) as mock_struct_logger,
    ):
        first = asyncio.create_task(process_inbound(_msg("第一則"), settings))
        await asyncio.wait_for(first_entered.wait(), timeout=2)
        second = asyncio.create_task(process_inbound(_msg("第二則"), settings))
        # The second turn must be parked on the room lock, not in the agent.
        await asyncio.sleep(0.05)
        assert trace == ["enter:第一則"]

        release_first.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=2)

    assert trace == ["enter:第一則", "exit:第一則", "enter:第二則", "exit:第二則"]
    assert [result.texts for result in results] == [["回覆 第一則"], ["回覆 第二則"]]
    # The wait is visible to an operator (docs/troubleshooting.md).
    mock_struct_logger.info.assert_called_once()
    event, kwargs = mock_struct_logger.info.call_args
    assert event == ("room_turn_queued",)
    assert kwargs["room_key"] == "line_room_AAA"
    assert kwargs["waited_ms"] >= 0


async def test_different_rooms_are_not_serialized(
    tmp_path: Path, room_locks: dict[str, asyncio.Lock]
) -> None:
    """Two rooms run concurrently: the second starts while the first is still blocked."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    both_running = asyncio.Event()
    entered: list[str] = []

    async def _ask(
        base_url: str,
        session_id: str,
        text: str,
        api_key: str,
        *,
        idle_timeout_seconds: float,
        max_seconds: float,
        system: str | None = None,
    ) -> AgentReply:
        entered.append(session_id)
        # The first room's turn only finishes once the second room's turn has
        # started, so a shared lock would deadlock this test into its timeout.
        if len(entered) < 2:
            await both_running.wait()
        else:
            both_running.set()
        return AgentReply(text="好")

    with (
        patch("alice_office_router.core.check_google_authorization", return_value=("ok", None)),
        patch(
            "alice_office_router.agent_turn.get_or_create_container",
            return_value="http://hermes_room:8642",
        ),
        patch("alice_office_router.agent_turn.ask_hermes_agent", new=_ask),
    ):
        await asyncio.wait_for(
            asyncio.gather(
                process_inbound(_msg("甲", room_key="line_room_A"), settings),
                process_inbound(_msg("乙", room_key="line_room_B"), settings),
            ),
            timeout=2,
        )

    assert entered == ["line_room_A", "line_room_B"]


async def test_unaddressed_group_message_is_observed_while_the_lock_is_held(
    tmp_path: Path, room_locks: dict[str, asyncio.Lock]
) -> None:
    """The observe short-circuit never waits on the room lock: background keeps accruing."""
    from alice_office_router.core import process_inbound

    settings = _settings(DATA_DIR=tmp_path)
    held = room_locks.setdefault("line_C1", asyncio.Lock())
    await held.acquire()

    try:
        with patch("alice_office_router.core.record_observed") as mock_record:
            result = await asyncio.wait_for(
                process_inbound(_group_msg("閒聊一句", addressed=False), settings), timeout=2
            )
    finally:
        held.release()

    assert result.texts == []
    assert result.envelope.outcome == "observed"
    mock_record.assert_called_once_with(settings, "line_C1", "U1", "王小明", "閒聊一句")
