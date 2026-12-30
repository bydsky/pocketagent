"""Agent abstraction: an AI coding assistant backend (Claude Code, Codex, tmux, ...)."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import AsyncIterator, Sequence

from .types import Event, FileAttachment, ImageAttachment


class AgentSession(ABC):
    """A running interactive session with a persistent or per-turn agent process."""

    @abstractmethod
    async def send(
        self,
        prompt: str,
        images: Sequence[ImageAttachment] = (),
        files: Sequence[FileAttachment] = (),
    ) -> None:
        """Send a user message (with optional attachments) to the agent."""

    @abstractmethod
    def events(self) -> AsyncIterator[Event]:
        """Async iterator of events emitted by the agent for the current/next turn."""

    @abstractmethod
    def alive(self) -> bool:
        """True if the underlying process/session is still usable."""

    @abstractmethod
    async def close(self) -> None:
        """Terminate the session and any underlying process."""

    @property
    def current_session_id(self) -> str | None:
        """Agent-managed session id for conversation continuity, if known."""
        return None

    # Whether this backend can emit a turn nobody sent a message for -- e.g.
    # claude_code's persistent process waking itself when a background
    # subagent/task finishes. Engine only watches sessions that set this, and
    # relies on has_buffered_output()/wait_for_output() below to deliver such
    # output promptly instead of leaving it to be mistaken for the reply to
    # the *next* inbound message.
    may_emit_unsolicited: bool = False

    def has_buffered_output(self) -> bool:
        """True if events are already waiting that no current turn is reading."""
        return False

    async def wait_for_output(self) -> None:
        """Return once has_buffered_output() is (or may be) true. Default: never."""
        await asyncio.Event().wait()


class Agent(ABC):
    """Factory for sessions backed by a specific agent CLI/tool."""

    name: str

    # Whether start_session's `model` argument does anything for this backend.
    # False lets callers (the built-in /model command) reject a switch up
    # front instead of silently discarding the session to no effect -- see
    # core/engine.py. Backends that drive an arbitrary terminal program
    # (tmux) set this False.
    supports_model_override: bool = True

    @abstractmethod
    async def start_session(
        self,
        session_id: str | None,
        work_dir: str,
        platform_system_prompt: str = "",
        show_footer: bool = False,
        model: str = "",
    ) -> AgentSession:
        """Create or resume an interactive session rooted at work_dir.

        session_id is the previously persisted agent-side session id (if any),
        used to resume a prior conversation. None starts a fresh session.
        platform_system_prompt, if set, comes from the platform's configured
        platform_system_prompt and is combined with this agent's own
        agent_system_prompt (a constructor-time option, set per agent in
        config); backends with no way to apply either to a session may
        ignore them. show_footer mirrors the resolved route's show_footer
        (see core/router.py): backends that fetch extra usage data purely to
        populate the reply footer (e.g. claude_code's rate-limit lookup)
        should skip that work when the channel isn't configured to show it;
        backends with no such cost can ignore it.

        model, if non-empty, is a per-session override of this agent's own
        configured model (set via the built-in /model command and persisted
        by SessionStore). Empty means "use whatever this agent was
        constructed with", which in turn may be empty, meaning "let the
        underlying CLI pick". Backends that can't select a model per session
        (e.g. tmux, which drives an arbitrary terminal program) ignore it.
        """

    async def stop(self) -> None:
        """Release any agent-wide resources. Default: no-op."""
