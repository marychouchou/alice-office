"""Channel-free orchestration: gate -> container -> agent -> reply texts.

`process_inbound` is the single entry point every channel adapter funnels into
once it has parsed its own wire format into an `InboundMessage`. It runs the
Google OAuth gate, resolves the room's Hermes agent container, asks the agent,
and *returns* the plain-text messages to send back to the room — it never
touches any channel's send API or reply tokens, so it stays directly unit
testable and reusable across adapters (see docs/channel-interface-design.md).

Alongside the texts it returns a `TurnEnvelope` draft describing how the turn
went (docs/logging-design.md §5.7). Core builds it but does not emit it: only
the adapter knows whether the reply actually reached the room, so the adapter
fills `delivered` and calls `conversation_log.record_turn`.

This module is only the dispatch pipeline and the room turn lock. What each
step does lives next door, one reason-for-change per module: a single agent
turn — container, session rotation and handoff, the Hermes call, the timeout
and failure notices — is `agent_turn`; warming a room's container and agent
before its first message is `warmup`; re-running a message parked for Google
authorization is `auth_links.resume_pending_auth`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

import structlog
from structlog.contextvars import bound_contextvars

from alice_office_router.agent_turn import AgentTurn, ask_agent, elapsed_ms
from alice_office_router.auth_links import publish_auth_links
from alice_office_router.calendar_guard import (
    UNVERIFIED_NOTE,
    is_unchecked_schedule,
    recheck_prompt,
)
from alice_office_router.channels.base import InboundMessage
from alice_office_router.config import Settings
from alice_office_router.container_manager import refresh_google_mount
from alice_office_router.conversation_log import Outcome, TurnEnvelope
from alice_office_router.file_links import publish_file_links
from alice_office_router.google_oauth import check_google_authorization, refresh_member_token
from alice_office_router.google_tokens import member_key_for, select_member_tokens
from alice_office_router.group_context import (
    DIRECT_SYSTEM_PROMPT,
    GOOGLE_AUTH_MISSING_HINT,
    GROUP_SYSTEM_PROMPT,
    build_group_prompt,
    clear_observed,
    is_silence,
    peek_observed,
    record_observed,
)
from alice_office_router.session_hygiene import (
    RESET_CONFIRMATION,
    check_reset_command,
    reset_session,
)
from alice_office_router.turn_context import annotate_message, build_turn_context

logger = logging.getLogger(__name__)
# Structured sink for the events an operator filters on by field (structlog
# events, not f-strings — docs/logging-design.md §5.1); the stdlib `logger`
# above still carries the legacy free-text lines.
struct_logger = structlog.stdlib.get_logger(__name__)

# One agent turn at a time per room. Hermes keeps one session per room, so two
# overlapping turns share it: both generations slow each other down and the two
# replies land interleaved in the chat window. The lock makes the room's turns a
# FIFO queue instead — a second message simply waits for the first to finish and
# is then processed normally, in arrival order. Deliberately unbounded: LINE's
# own rate limits already cap how fast a room can enqueue.
#
# Process-local, like the rest of core's in-memory state: the router runs a
# single uvicorn worker (docker-compose.yml), so an asyncio.Lock covers every
# turn in the deployment. A multi-worker or multi-host deployment would have to
# replace this with a shared lock (Redis, or a file lock under the room's state
# dir). One entry per room that has ever spoken, never evicted — bounded by the
# number of rooms, which already costs a container each.
_room_locks: dict[str, asyncio.Lock] = {}

# Outcomes whose inbound text Hermes already wrote to the room's state.db, so
# the envelope must not keep a second copy: "replied", and "silence" — the agent
# answered, it just answered with the silence token. "agent_failed" is
# deliberately NOT here: half its cases (container down, connection refused)
# never reached Hermes, and then this envelope is the only record of what the
# user said (see scripts/conversations.py `_is_missing_from_state_db`).
_TEXT_IN_STATE_DB: frozenset[Outcome] = frozenset({"replied", "silence"})


@dataclass(frozen=True)
class RouteResult:
    """What `_route` decided for one inbound message, before delivery.

    Attributes:
        texts: Texts to send back to the room, in delivery order.
        outcome: How the turn ended (see conversation_log.Outcome).
        gate_status: The Google OAuth gate's verdict ("ok", "unauthorized",
            "notice"), "auth_link" when the reply carried an authorization link
            instead, or None when the gate was short-circuited (observe, reset).
        session_id: The session id sent to Hermes, if an agent call was made.
        rotated: Whether this turn rotated the room's session epoch.
        agent_duration_ms: Wall time of the agent HTTP call, if it ran.
        prompt_tokens: The reply's reported prompt_tokens, if any.
        tool_calls: How many tool calls Hermes made this turn, if known.
        api_calls: How many internal LLM API calls this turn made, if known.
        error: Short reason string when the turn failed; None otherwise.
    """

    texts: list[str] = field(default_factory=list)
    outcome: Outcome = "replied"
    gate_status: str | None = None
    session_id: str | None = None
    rotated: bool = False
    agent_duration_ms: float | None = None
    prompt_tokens: int | None = None
    tool_calls: int | None = None
    api_calls: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class InboundResult:
    """What `process_inbound` hands back to the calling adapter.

    Attributes:
        texts: Texts to send back to the room, in delivery order.
        envelope: The turn's record, complete except for `delivered` — the
            adapter fills that in after sending and calls record_turn.
    """

    texts: list[str]
    envelope: TurnEnvelope


def _context_value(key: str) -> str | None:
    """Read one string field out of the bound structlog context.

    Args:
        key: The contextvar name ("request_id", "event_id").

    Returns:
        The bound value when it is a string, else None — so a turn running
        outside any HTTP request simply records None instead of branching.
    """
    value = structlog.contextvars.get_contextvars().get(key)
    return value if isinstance(value, str) else None


def _system_for_turn(prompt: str, extra: str | None) -> str:
    """Layer this turn's own notes on top of a channel's system prompt.

    Args:
        prompt: The room-shape system prompt for this turn (DIRECT or GROUP).
        extra: What this turn alone adds, or None when it adds nothing.

    Returns:
        The prompt, today's date table (turn_context) and any extra note,
        separated by blank lines.
    """
    parts = (prompt, build_turn_context(datetime.now(UTC)), extra)
    return "\n\n".join(part for part in parts if part is not None)


async def _ask_checked(room_key: str, prompt: str, config: Settings, *, system: str) -> AgentTurn:
    """Ask the agent, sending it back once if it described a calendar it did not read.

    Args:
        room_key: The room key core routes on.
        prompt: The user's message as the agent should see it, without the
            per-turn annotation.
        config: Application settings.
        system: The full system prompt for this turn.

    Returns:
        The turn to deliver. After a second ask it is that one, with both asks'
        costs added up; the unchecked first answer is never delivered.
    """
    first = await ask_agent(
        room_key, annotate_message(prompt, datetime.now(UTC)), config, system=system
    )
    if first.outcome != "replied" or not is_unchecked_schedule(first.text, first.tool_calls):
        return first
    second = await ask_agent(
        room_key, annotate_message(recheck_prompt(prompt), datetime.now(UTC)), config, system=system
    )
    unchecked = is_unchecked_schedule(second.text, second.tool_calls)
    struct_logger.warning("unchecked_schedule_reply", room_key=room_key, still_unchecked=unchecked)
    return replace(
        second,
        text=f"{second.text}\n\n{UNVERIFIED_NOTE}" if unchecked else second.text,
        rotated=first.rotated or second.rotated,
        duration_ms=(first.duration_ms or 0) + (second.duration_ms or 0),
        api_calls=(first.api_calls or 0) + (second.api_calls or 0),
    )


async def _ask_group_agent(
    msg: InboundMessage, config: Settings, *, extra_system: str | None = None
) -> AgentTurn:
    """Ask the agent for an addressed group message, managing buffer and silence.

    Folds the room's observed background into a tagged prompt (design §7), asks
    the agent under the group system message, then clears only the records that
    were folded in (a failure keeps the whole context for a retry; and any
    unaddressed message observed during the agent call survives, since only the
    peeked records are dropped — see group_context.clear_observed), and drops a
    silence-token reply.

    The early return keys on the outcome, not on `text`: an "agent_failed" turn
    now carries a fixed notice, and that notice must neither clear the observed
    background (the context is still owed a retry) nor be tested against the
    silence token.

    Args:
        msg: The addressed group inbound message.
        config: Application settings.
        extra_system: What this turn alone adds to GROUP_SYSTEM_PROMPT, or None.

    Returns:
        The AgentTurn from the underlying call, re-labelled "silence" (with no
        text) when the agent deliberately chose not to answer.
    """
    observed = peek_observed(config, msg.room_key)
    prompt = build_group_prompt(observed, msg)
    turn = await _ask_checked(
        msg.room_key, prompt, config, system=_system_for_turn(GROUP_SYSTEM_PROMPT, extra_system)
    )
    # "replied" is the only outcome that folds the background in; the `is None`
    # half is for the type checker only — a "replied" turn always carries text.
    if turn.outcome != "replied" or turn.text is None:
        return turn
    clear_observed(config, msg.room_key, observed)
    if is_silence(turn.text):
        return replace(turn, outcome="silence", text=None)
    return turn


async def _reply_for(
    msg: InboundMessage, config: Settings, *, extra_system: str | None = None
) -> AgentTurn:
    """Ask the agent for a reply, taking the group path for group messages.

    Args:
        msg: The inbound message (already past the observe short-circuit, so a
            group message here is one addressed to the bot).
        config: Application settings.
        extra_system: What this turn alone adds to the room-shape system prompt
            — currently GOOGLE_AUTH_MISSING_HINT when the router already knows
            the speaker has no Google token. None on an ordinary turn.

    Returns:
        The turn's AgentTurn; its `text` is None when nothing should be
        delivered.
    """
    if msg.is_group:
        return await _ask_group_agent(msg, config, extra_system=extra_system)
    return await _ask_checked(
        msg.room_key, msg.text, config, system=_system_for_turn(DIRECT_SYSTEM_PROMPT, extra_system)
    )


@asynccontextmanager
async def _room_turn(room_key: str) -> AsyncIterator[None]:
    """Hold the room's turn lock for the body, logging any wait it caused.

    Args:
        room_key: The room key core routes on; one lock per distinct value.

    Yields:
        None, with the room's lock held — released on exit, including when the
        body raises.
    """
    lock = _room_locks.setdefault(room_key, asyncio.Lock())
    queued = lock.locked()
    started = time.perf_counter()
    async with lock:
        if queued:
            struct_logger.info("room_turn_queued", room_key=room_key, waited_ms=elapsed_ms(started))
        yield


async def _take_turn(msg: InboundMessage, config: Settings) -> RouteResult:
    """Run the room-exclusive half of the pipeline for one inbound message.

    Everything here either mutates the room's state (session epoch, observed
    buffer) or talks to its single Hermes session, so the caller holds the
    room's turn lock around the whole function.

    Args:
        msg: The inbound message, already past the observe short-circuit.
        config: Application settings.

    Returns:
        A RouteResult with the texts to deliver and everything the turn
        envelope records about how the turn went.
    """
    # Manual session reset, before the token swap and the gate: rotate to a fresh epoch
    # (no handoff — a deliberate clean slate), drop any group background so
    # it can't leak into the new epoch, and confirm without an agent turn.
    if check_reset_command(msg, config):
        reset_session(config, msg.room_key)
        clear_observed(config, msg.room_key, peek_observed(config, msg.room_key))
        return RouteResult(texts=[RESET_CONFIRMATION], outcome="reset")

    # Point the room's tokens.json at this speaker's own Google token file
    # before anything can reach a Google MCP. _take_turn holds the room's
    # turn lock, which is what makes the swap safe: it can only ever land
    # between turns, never under a tool call already using the file.
    member = member_key_for(msg)
    swapped = await asyncio.to_thread(select_member_tokens, config, msg.room_key, member)
    if swapped:
        # Docker Desktop for macOS leaves the container's view of the replaced
        # symlink stuck at EINVAL until something opendir()s the mount; see
        # container_manager.refresh_google_mount. Still inside the room lock,
        # still before the agent turn — the MCPs must not read it in between.
        await asyncio.to_thread(refresh_google_mount, msg.room_key)

    # Same window, same reason: renew the token now, because nothing inside the
    # room can once the turn is running. Before the gate, so a refresh token
    # Google has revoked is already reported as "unauthorized" below.
    await refresh_member_token(config, msg.room_key, member)

    # Never blocks a message since 2026-09-18. It reports two things instead:
    # "your token predates the Drive scope" rides ahead of the reply, and
    # "this speaker has no token at all" goes to the agent, not the room.
    status, message = check_google_authorization(msg.room_key, member, config)

    texts: list[str] = []
    if status == "notice" and message is not None:
        texts.append(message)

    # Told up front rather than inferred later: the marker rule in the system
    # prompts only fires once a Google tool has failed, and the third-party
    # calendar MCP's credential errors have already been seen to read as
    # something else entirely (group_context.GOOGLE_AUTH_MISSING_HINT).
    hint = GOOGLE_AUTH_MISSING_HINT if status == "unauthorized" else None
    turn = await _reply_for(msg, config, extra_system=hint)
    if turn.text is not None:
        # The one seam every agent reply passes through, for both 1:1 and
        # group turns, after the silence token has been filtered out and
        # still inside the room's lock — so publishing a file is serialized
        # against the room's next turn (file_links.publish_file_links). The
        # notices above never carry a marker, which is why they skip it.
        text = await publish_file_links(turn.text, msg.room_key, config)
        # Second seam, same lock, same reason: a Google tool that reported "no
        # token" made the agent paste google-auth://request, which only the
        # router can turn into this speaker's own authorization link
        # (auth_links.publish_auth_links). An issued link outranks whatever
        # the gate had to say — the turn's headline is now "go authorize".
        text, requested = await publish_auth_links(text, msg, config)
        if requested:
            status = "auth_link"
        texts.append(text)
    return RouteResult(
        texts=texts,
        outcome=turn.outcome,
        gate_status=status,
        session_id=turn.session_id,
        rotated=turn.rotated,
        agent_duration_ms=turn.duration_ms,
        prompt_tokens=turn.prompt_tokens,
        tool_calls=turn.tool_calls,
        api_calls=turn.api_calls,
        error=turn.error,
    )


async def _route(msg: InboundMessage, config: Settings) -> RouteResult:
    """Decide what one inbound message produces, without delivering anything.

    The whole pipeline in outcome order: an unaddressed group message is only
    observed; a manual reset command rotates the room's session and confirms
    without an agent turn; otherwise the agent runs, with the Google gate's
    "notice" message, if any, riding ahead of its reply.

    Everything from the reset command onwards runs under the room's turn lock,
    so a room's messages queue instead of overlapping (`_room_locks`). The
    observe short-circuit stays outside it on purpose: recording background
    while the room's agent is mid-turn is exactly what the buffer is for, and
    group_context.clear_observed is already written to survive that overlap.

    Args:
        msg: The normalized inbound message (identity + plain text).
        config: Application settings.

    Returns:
        A RouteResult with the texts to deliver and everything the turn
        envelope records about how the turn went.
    """
    # Observe short-circuit, before the OAuth gate and before the lock: an
    # unaddressed group message must neither ask the agent nor trigger an auth
    # prompt; it only accumulates background for the room's next real turn to
    # carry.
    if msg.is_group and not msg.addressed:
        record_observed(config, msg.room_key, msg.sender_id, msg.sender_name, msg.text)
        return RouteResult(outcome="observed")

    async with _room_turn(msg.room_key):
        return await _take_turn(msg, config)


def _draft_envelope(msg: InboundMessage, result: RouteResult) -> TurnEnvelope:
    """Build the turn's envelope draft, everything but `delivered`.

    Args:
        msg: The inbound message this turn handled.
        result: What `_route` decided for it.

    Returns:
        A TurnEnvelope with `delivered=None` for the adapter to fill in.
        `inbound_text` is carried only for the outcomes Hermes did not record
        itself (`_TEXT_IN_STATE_DB`) — duplicating a turn that state.db already
        holds in full would just be a second copy of the content (§5.7).
    """
    return TurnEnvelope(
        request_id=_context_value("request_id"),
        event_id=_context_value("event_id"),
        channel=msg.channel,
        room_key=msg.room_key,
        session_id=result.session_id,
        outcome=result.outcome,
        inbound_text=None if result.outcome in _TEXT_IN_STATE_DB else msg.text,
        is_group=msg.is_group,
        addressed=msg.addressed,
        sender_id=msg.sender_id,
        sender_name=msg.sender_name,
        gate_status=result.gate_status,
        rotated=result.rotated,
        agent_duration_ms=result.agent_duration_ms,
        prompt_tokens=result.prompt_tokens,
        tool_calls=result.tool_calls,
        api_calls=result.api_calls,
        error=result.error,
    )


async def process_inbound(msg: InboundMessage, config: Settings) -> InboundResult:
    """Run the channel-free pipeline for one inbound message.

    A thin wrapper over `_route` that binds the room's log context and turns
    the routing decision into the adapter's two deliverables: the texts to
    send, and the turn envelope to record after sending. Concurrent calls for
    the *same* room are serialized (see `_route`), so this may not return until
    that room's previous turn has finished; different rooms never wait on each
    other.

    Args:
        msg: The normalized inbound message (identity + plain text).
        config: Application settings.

    Returns:
        An InboundResult. `texts` are in delivery order: an unaddressed group
        message is only observed and returns nothing; a manual reset command
        rotates the room's session and returns only the fixed confirmation
        (agent not called); gate "notice" returns the notice followed by the
        agent reply; "ok" returns just the agent reply. A container/agent
        failure delivers a fixed notice in place of the reply (the timeout
        wording when the router stopped waiting), so the room is never answered
        with silence; only a silence-token group reply delivers nothing beyond
        any notice. `envelope` records which of those happened.
    """
    # Every line logged downstream of here — gate, container, agent, session —
    # carries this room_key (docs/logging-design.md §5.1); unbound on exit, so a
    # background task handling another room never inherits it.
    with bound_contextvars(room_key=msg.room_key):
        result = await _route(msg, config)
        return InboundResult(texts=result.texts, envelope=_draft_envelope(msg, result))
