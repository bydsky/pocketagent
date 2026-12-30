"""Wires together: platform message -> commands -> routing -> agent -> reply."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .bilingual import clean_reply
from .agent import Agent, AgentSession
from .commands import CommandRegistry, CustomCommand
from .file_requests import FileRequestError, extract_file_requests, resolve_outbound_file, send_file_instructions
from .platform import Platform
from .utils import format_duration, parse_relative_duration
from .router import ResolvedRoute, Router
from .schedule_requests import (
    SCHEDULE_TASK_INSTRUCTIONS,
    ScheduleRequestError,
    extract_list_task_requests,
    extract_remove_task_requests,
    extract_schedule_requests,
)
from .scheduled_tasks import ScheduledTask, append_scheduled_task, load_scheduled_tasks, remove_scheduled_task
from .scheduler import OneShotScheduler
from .session_store import SessionStore
from .types import Event, EventType, Message

logger = logging.getLogger(__name__)


def _format_footer(event: Event) -> str:
    """Build a "`model · effort · N tokens · ctx:%  5h:%  7d:%  $cost`" inline-code
    footer from whatever the agent reported.

    event.model is already display-formatted by whichever agent backend set it
    (see claude_code._format_model_name) -- the engine stays agent-agnostic and
    just passes it through. Only claude_code's RESULT event currently carries
    model/cost_usd/context_used_pct/rate_limit_*_pct (see its module docstring);
    codex's RESULT event has none of these, so it just gets a token count, and a
    fully empty event (e.g. in tests) gets no footer at all.
    """

    parts = []
    if event.model:
        parts.append(event.model)
    if event.effort:
        parts.append(event.effort)
    total_tokens = event.input_tokens + event.output_tokens
    if total_tokens:
        parts.append(f"{total_tokens} tokens")
    if event.context_used_pct is not None:
        parts.append(f"ctx:{event.context_used_pct}%")
    if event.rate_limit_5h_pct is not None:
        reset = f"({event.rate_limit_5h_reset_in})" if event.rate_limit_5h_reset_in else ""
        parts.append(f"5h:{event.rate_limit_5h_pct}%{reset}")
    if event.rate_limit_7d_pct is not None:
        reset = f"({event.rate_limit_7d_reset_in})" if event.rate_limit_7d_reset_in else ""
        parts.append(f"7d:{event.rate_limit_7d_pct}%{reset}")
    if event.cost_usd is not None:
        parts.append(f"${event.cost_usd:.4f}")
    return f"`{' · '.join(parts)}`" if parts else ""


def _format_eta(retry_at: datetime) -> str:
    return format_duration(max(timedelta(0), retry_at - datetime.now(retry_at.tzinfo)))


class Engine:
    # Names of the built-in /scheduled and /unschedule commands registered
    # by _register_builtin_commands -- a user's own custom command of the
    # same name takes precedence (that check lives in
    # _register_builtin_commands itself).
    _LIST_SCHEDULED_COMMAND = "scheduled"
    _UNSCHEDULE_COMMAND = "unschedule"
    _MODEL_COMMAND = "model"
    _NEW_SESSION_COMMAND = "new"

    def __init__(
        self,
        agents: dict[str, Agent],
        routers: dict[str, Router],
        session_store: SessionStore,
        commands: CommandRegistry,
        scheduled_tasks_dir: Path | None = None,
    ) -> None:
        self.agents = agents
        self.routers = routers
        self.session_store = session_store
        self.commands = commands
        # Where to append scheduled_tasks.toml entries requested by an agent
        # via a ```schedule-task``` block in its reply -- see
        # core/schedule_requests.py. None disables the feature entirely (no
        # system-prompt instructions, no /scheduled or /unschedule commands,
        # and any schedule-task-family block found is reported back as an
        # error instead of being actioned).
        self._scheduled_tasks_dir = scheduled_tasks_dir
        self._register_builtin_commands()
        self._session_locks: dict[str, asyncio.Lock] = {}
        # Usage-limit backlog: keyed by agent_name, since the underlying limit
        # is account-wide (shared by every channel routed to that agent), not
        # per-channel. A timer present in _rate_limit_timers means that agent
        # is currently exhausted; its run_at is the next retry instant. Held
        # only in memory -- a restart drops anything queued, same as live
        # (non-persisted) AgentSessions.
        self._rate_limit_timers: dict[str, OneShotScheduler] = {}
        self._rate_limit_backlog: dict[str, list[tuple[Platform, Message]]] = {}
        # Unsolicited-turn delivery (see AgentSession.may_emit_unsolicited):
        # the last inbound message per session_key says where a self-started
        # turn's output should be posted, and _output_watchers holds one
        # background task per live session waiting for such output.
        self._last_inbound: dict[str, tuple[Platform, Message, ResolvedRoute]] = {}
        self._output_watchers: dict[str, tuple[AgentSession, asyncio.Task]] = {}

    async def on_message(self, platform: Platform, msg: Message) -> None:
        try:
            await self._handle(platform, msg)
        except Exception:
            logger.exception("error handling message session_key=%s", msg.session_key)
            await platform.reply(msg.reply_ctx, "Sorry, something went wrong handling that message.")

    async def _handle(self, platform: Platform, msg: Message) -> None:
        router = self.routers.get(msg.platform)
        if router is None:
            await platform.reply(
                msg.reply_ctx, f"No routing configured for platform '{msg.platform}'."
            )
            return
        route = router.resolve(msg.channel_key or msg.channel_id, msg.chat_name)

        # Serialize per session_key: a second message arriving while the agent
        # is still working a prior one must queue rather than race it (the
        # claude_code backend speaks one stdin/stdout turn at a time, and a
        # concurrent send() would corrupt that stream).
        lock = self._session_locks.setdefault(msg.session_key, asyncio.Lock())
        if lock.locked():
            await platform.send(
                msg.reply_ctx,
                "Still working on a previous message in this conversation -- "
                "yours is queued and will run next.",
            )

        async with lock:
            await self._handle_locked(platform, msg, route)

    def _register_builtin_commands(self) -> None:
        """Register /new, /model, /scheduled and /unschedule as real CommandRegistry entries.

        Unlike the hardcoded-in-Engine approach this replaced, going through
        CommandRegistry means platforms that list `commands.all()` to
        register real slash commands / autocomplete (Discord, Telegram) pick
        these up automatically too. Skipped per-name if the user already
        defined their own command of that name in config -- theirs wins.

        The two scheduling commands are additionally gated on
        scheduled_tasks_dir, since without it there's no file to act on;
        /new and /model have no such dependency and are always registered.
        """

        if self.commands.resolve(self._NEW_SESSION_COMMAND) is None:
            self.commands.add(
                CustomCommand(
                    name=self._NEW_SESSION_COMMAND,
                    builtin="new_session",
                    description="Start a new conversation (the current one is not continued)",
                )
            )

        if self.commands.resolve(self._MODEL_COMMAND) is None:
            self.commands.add(
                CustomCommand(
                    name=self._MODEL_COMMAND,
                    builtin="set_model",
                    description="Show or switch the model for this conversation",
                )
            )
        if self._scheduled_tasks_dir is None:
            return
        if self.commands.resolve(self._LIST_SCHEDULED_COMMAND) is None:
            self.commands.add(
                CustomCommand(
                    name=self._LIST_SCHEDULED_COMMAND,
                    builtin="list_scheduled_tasks",
                    description="List scheduled tasks for this conversation",
                )
            )
        if self.commands.resolve(self._UNSCHEDULE_COMMAND) is None:
            self.commands.add(
                CustomCommand(
                    name=self._UNSCHEDULE_COMMAND,
                    builtin="remove_scheduled_task",
                    description="Remove a scheduled task by id",
                )
            )

    async def _handle_locked(self, platform: Platform, msg: Message, route: ResolvedRoute) -> None:
        expanded = self.commands.expand(msg.content)
        if expanded is not None:
            cmd, expanded_text = expanded
            if cmd.builtin is not None:
                await self._handle_builtin_command(cmd, expanded_text, platform, msg, route)
                return
            if cmd.exec is not None:
                async with platform.typing(msg.reply_ctx):
                    output = await self._run_exec(expanded_text, str(route.work_dir))
                await platform.reply(msg.reply_ctx, output)
                return
            msg.content = expanded_text

        agent = self.agents.get(route.agent_name)
        if agent is None:
            await platform.reply(
                msg.reply_ctx, f"No agent configured named '{route.agent_name}'."
            )
            return

        timer = self._rate_limit_timers.get(route.agent_name)
        if timer is not None:
            await self._queue_for_retry(route.agent_name, platform, msg, timer.run_at)
            return

        prompt_sections = [route.platform_system_prompt]
        if self._scheduled_tasks_dir is not None:
            prompt_sections.append(SCHEDULE_TASK_INSTRUCTIONS)
        if platform.supports_files:
            prompt_sections.append(send_file_instructions(route.work_dir))
        platform_system_prompt = "\n\n".join(s for s in prompt_sections if s)

        async with platform.typing(msg.reply_ctx):
            session = await self.session_store.get_or_create(
                msg.session_key,
                agent,
                str(route.work_dir),
                platform_system_prompt,
                route.show_footer,
            )
            # Anything already buffered is a turn the agent started on its own
            # (e.g. a background task finished) that the watcher hasn't posted
            # yet. Consuming it here first keeps it from being taken as this
            # message's reply -- which would shift every later reply by one.
            await self._drain_unsolicited(session, platform, msg, route)
            prompt = msg.content
            if msg.quoted_content:
                prompt = f"> {msg.quoted_content}\n\n{msg.content}"
            await session.send(prompt, msg.images, msg.files)
            await self._consume_turn(session, platform, msg, route)

        self._last_inbound[msg.session_key] = (platform, msg, route)
        self._ensure_output_watcher(msg.session_key, session)

    async def _consume_turn(
        self,
        session: AgentSession,
        platform: Platform,
        msg: Message,
        route: ResolvedRoute,
        unsolicited: bool = False,
    ) -> None:
        """Read one turn's events up to its done event and deliver the result.

        unsolicited=True means nobody sent this turn a message (see
        _drain_unsolicited): it's posted with platform.send rather than as a
        reply to `msg` (which is merely the last inbound message, used for
        routing), and a usage-limit error isn't queued for retry since there
        is no prompt of ours to replay.
        """

        deliver = platform.send if unsolicited else platform.reply
        text_parts: list[str] = []
        async for event in session.events():
            if event.session_id:
                self.session_store.set_resume_id(msg.session_key, event.session_id)
            if event.type == EventType.TEXT:
                text_parts.append(event.content)
            if event.done:
                if event.type == EventType.ERROR:
                    error_text = event.error or "agent reported an error"
                    if event.rate_limit_retry_at is not None:
                        self._mark_rate_limited(route.agent_name, event.rate_limit_retry_at)
                        if not unsolicited:
                            await self._queue_for_retry(
                                route.agent_name, platform, msg, event.rate_limit_retry_at
                            )
                            return
                    await deliver(msg.reply_ctx, f"Error: {error_text}")
                    return
                # Each TEXT event is a whole assistant message (the text before or
                # between tool calls), and none ends with a newline. Gluing them with
                # "" put one message's last line (often a bilingual translation) and
                # the next message's first line on a single mixed line, which then
                # was quoted wrongly or not at all.
                final_text = clean_reply("\n\n".join(text_parts) or event.content)
                final_text = self._apply_schedule_requests(final_text, msg)
                final_text, file_paths = self._apply_file_requests(final_text, platform, route)
                footer = _format_footer(event) if route.show_footer else ""
                if footer:
                    final_text = f"{final_text}\n\n{footer}" if final_text else footer
                if final_text:
                    await deliver(msg.reply_ctx, final_text)
                if file_paths:
                    await self._send_files(platform, msg, file_paths)
                self._maybe_mark_rate_limited_from_usage(route.agent_name, event)
                return

    async def _drain_unsolicited(
        self, session: AgentSession, platform: Platform, msg: Message, route: ResolvedRoute
    ) -> None:
        """Deliver every turn already buffered on `session`. Caller holds the session lock."""

        if not (session.alive() and session.has_buffered_output()):
            return
        # Post by channel id rather than through msg.reply_ctx: that may be a
        # Discord slash-command interaction, whose followup token expires 15
        # minutes after the command -- long before a background task might
        # finish. Same channel either way, since session_key pins it.
        try:
            ctx = await platform.make_channel_ctx(msg.channel_id)
            msg = dataclasses.replace(msg, reply_ctx=ctx)
        except NotImplementedError:
            pass
        except Exception:
            logger.exception("make_channel_ctx failed session_key=%s; using reply_ctx", msg.session_key)
        while session.alive() and session.has_buffered_output():
            logger.info("delivering unsolicited agent turn session_key=%s", msg.session_key)
            await self._consume_turn(session, platform, msg, route, unsolicited=True)

    def _ensure_output_watcher(self, session_key: str, session: AgentSession) -> None:
        if not session.may_emit_unsolicited:
            return
        current = self._output_watchers.get(session_key)
        if current is not None and current[0] is session and not current[1].done():
            return
        if current is not None:
            current[1].cancel()
        task = asyncio.create_task(self._watch_output(session_key, session))
        self._output_watchers[session_key] = (session, task)

    async def _watch_output(self, session_key: str, session: AgentSession) -> None:
        """Post turns the agent starts on its own while no message is in flight.

        Wakes whenever the session buffers output; output belonging to an
        in-flight turn is read by that turn's own handler (which holds the
        lock), so after taking the lock this only acts if something is still
        buffered. Exits once the session dies or is replaced (daily reset,
        /model), re-checking periodically in case a closed session's reader
        stops without ever signalling.
        """

        try:
            while True:
                try:
                    await asyncio.wait_for(session.wait_for_output(), timeout=300)
                except asyncio.TimeoutError:
                    pass
                if not session.alive() or self.session_store.live(session_key) is not session:
                    return
                if not session.has_buffered_output():
                    continue
                lock = self._session_locks.setdefault(session_key, asyncio.Lock())
                async with lock:
                    if self.session_store.live(session_key) is not session:
                        return
                    target = self._last_inbound.get(session_key)
                    if target is None:
                        continue
                    platform, msg, route = target
                    try:
                        await self._drain_unsolicited(session, platform, msg, route)
                    except Exception:
                        logger.exception(
                            "error delivering unsolicited output session_key=%s", session_key
                        )
        except asyncio.CancelledError:
            pass
        finally:
            current = self._output_watchers.get(session_key)
            if current is not None and current[0] is session:
                del self._output_watchers[session_key]

    def _apply_schedule_requests(self, text: str, msg: Message) -> str:
        """Strip any schedule-task/list-scheduled-tasks/remove-schedule-task
        blocks out of `text` and act on them.

        platform/channel_id/user_id come from `msg` (the real incoming
        message), never from any block itself, so the agent can only ever
        add/list/remove tasks tied to the channel/user it's actually
        replying to, never another conversation's.
        """

        cleaned, add_requests = extract_schedule_requests(text)
        cleaned, list_count = extract_list_task_requests(cleaned)
        cleaned, remove_requests = extract_remove_task_requests(cleaned)

        if not add_requests and not list_count and not remove_requests:
            return text

        notes: list[str] = [
            *self._process_add_requests(add_requests, msg),
            *self._process_list_requests(list_count, msg),
            *self._process_remove_requests(remove_requests, msg),
        ]

        note_text = "\n".join(notes)
        return f"{cleaned}\n\n{note_text}" if cleaned else note_text

    def _apply_file_requests(
        self, text: str, platform: Platform, route: ResolvedRoute
    ) -> tuple[str, list[Path]]:
        """Strip any ```send-file``` blocks out of `text` and resolve their paths.

        Paths are resolved against route.work_dir and must stay inside it
        (see core/file_requests.resolve_outbound_file). Returns the cleaned
        text -- with a note appended for each block that can't be sent --
        and the files that can.
        """

        cleaned, requests = extract_file_requests(text)
        if not requests:
            return text, []

        notes: list[str] = []
        paths: list[Path] = []
        for request in requests:
            if isinstance(request, FileRequestError):
                notes.append(f"Couldn't send that file: {request.detail}")
                continue
            if not platform.supports_files:
                notes.append(f"Couldn't send '{request.path}': this platform doesn't support attachments.")
                continue
            try:
                paths.append(resolve_outbound_file(route.work_dir, request.path, platform.max_upload_bytes))
            except ValueError as exc:
                notes.append(f"Couldn't send that file: {exc}")

        if notes:
            note_text = "\n".join(notes)
            cleaned = f"{cleaned}\n\n{note_text}" if cleaned else note_text
        return cleaned, paths

    async def _send_files(self, platform: Platform, msg: Message, paths: list[Path]) -> None:
        try:
            await platform.send_files(msg.reply_ctx, paths)
        except Exception:
            logger.exception("failed to send %d file(s) session_key=%s", len(paths), msg.session_key)
            names = ", ".join(p.name for p in paths)
            await platform.send(msg.reply_ctx, f"Couldn't upload {names}.")

    def _process_add_requests(self, requests: list, msg: Message) -> list[str]:
        notes: list[str] = []
        for request in requests:
            if isinstance(request, ScheduleRequestError):
                notes.append(f"Couldn't schedule that: {request.detail}")
                continue
            if self._scheduled_tasks_dir is None:
                notes.append("Couldn't schedule that: scheduled tasks aren't configured on this server.")
                continue
            task = ScheduledTask(
                platform=msg.platform,
                channel_id=msg.channel_id,
                user_id=msg.user_id,
                prompt=request.prompt,
                cron=request.cron,
                timezone=request.timezone,
                interval_weeks=request.interval_weeks,
                run_at=request.run_at,
            )
            try:
                task_id = append_scheduled_task(self._scheduled_tasks_dir, task)
            except OSError:
                logger.exception("failed to append scheduled task")
                notes.append("Couldn't schedule that: failed to save it.")
                continue
            if request.run_at:
                when = f"'{request.run_at}' {request.timezone}".strip()
                notes.append(f"Scheduled once at {when} (id: {task_id}).")
            else:
                cadence = "" if request.interval_weeks == 1 else f" (every {request.interval_weeks} weeks)"
                when = f"'{request.cron}' {request.timezone}".strip()
                notes.append(f"Scheduled {when}{cadence} (id: {task_id}).")
        return notes

    def _process_list_requests(self, count: int, msg: Message) -> list[str]:
        if count == 0:
            return []
        return [self._list_scheduled_tasks_text(msg)] * count

    def _process_remove_requests(self, requests: list, msg: Message) -> list[str]:
        notes: list[str] = []
        for request in requests:
            if isinstance(request, ScheduleRequestError):
                notes.append(f"Couldn't remove that: {request.detail}")
                continue
            notes.append(self._remove_scheduled_task_text(msg, request.id))
        return notes

    def _list_scheduled_tasks_text(self, msg: Message) -> str:
        """Format the scheduled tasks belonging to msg's (platform, channel_id,
        user_id) -- shared by the ```list-scheduled-tasks``` block and the
        /scheduled command."""

        if self._scheduled_tasks_dir is None:
            return "Couldn't list scheduled tasks: scheduled tasks aren't configured on this server."
        try:
            tasks = load_scheduled_tasks(self._scheduled_tasks_dir)
        except Exception:
            logger.exception("failed to load scheduled tasks for listing")
            return "Couldn't list scheduled tasks: failed to read them."

        matching = [
            t
            for t in tasks
            if t.platform == msg.platform and t.channel_id == msg.channel_id and t.user_id == msg.user_id
        ]
        if not matching:
            return "No scheduled tasks for this conversation."
        lines = []
        for t in matching:
            if t.run_at:
                when = f"once at '{t.run_at}'{f' {t.timezone}' if t.timezone else ''}"
                lines.append(f"- id: {t.id} -- {when} -- {t.prompt}")
            else:
                when = f"'{t.cron}'{f' {t.timezone}' if t.timezone else ''}"
                cadence = f" (every {t.interval_weeks} weeks)" if t.interval_weeks != 1 else ""
                lines.append(f"- id: {t.id} -- {when}{cadence} -- {t.prompt}")
        return "Scheduled tasks for this conversation:\n" + "\n".join(lines)

    def _remove_scheduled_task_text(self, msg: Message, task_id: str) -> str:
        """Remove the entry `task_id` scoped to msg's (platform, channel_id,
        user_id) and report the outcome -- shared by the
        ```remove-schedule-task``` block and the /unschedule command."""

        if self._scheduled_tasks_dir is None:
            return "Couldn't remove that: scheduled tasks aren't configured on this server."
        try:
            removed = remove_scheduled_task(
                self._scheduled_tasks_dir, task_id, msg.platform, msg.channel_id, msg.user_id
            )
        except OSError:
            logger.exception("failed to remove scheduled task")
            return "Couldn't remove that: failed to update the file."
        if removed:
            return f"Removed scheduled task (id: {task_id})."
        return f"Couldn't find a scheduled task with id '{task_id}' in this conversation."

    async def _handle_builtin_command(
        self, cmd: CustomCommand, args_text: str, platform: Platform, msg: Message,
        route: ResolvedRoute,
    ) -> None:
        if cmd.builtin == "list_scheduled_tasks":
            await platform.reply(msg.reply_ctx, self._list_scheduled_tasks_text(msg))
            return
        if cmd.builtin == "remove_scheduled_task":
            args = args_text.split()
            if not args:
                await platform.reply(
                    msg.reply_ctx,
                    f"Usage: /{self._UNSCHEDULE_COMMAND} <id> -- see /{self._LIST_SCHEDULED_COMMAND} for ids.",
                )
                return
            await platform.reply(msg.reply_ctx, self._remove_scheduled_task_text(msg, args[0]))
            return
        if cmd.builtin == "new_session":
            await platform.reply(msg.reply_ctx, await self._new_session_text(msg))
            return
        if cmd.builtin == "set_model":
            await platform.reply(msg.reply_ctx, await self._set_model_text(msg, args_text, route))
            return
        raise AssertionError(f"unknown builtin command {cmd.builtin!r}")

    async def _new_session_text(self, msg: Message) -> str:
        """Handle `/new`: drop this conversation's live agent session and its
        resume id, so the next message starts a brand-new agent session --
        what the daily reset does, for just this session_key and on demand.

        The /model override is deliberately kept: it lives in
        model_overrides.json, separate from resume ids, precisely so a chosen
        model outlives a conversation reset.
        """

        if not self.session_store.has_session(msg.session_key):
            return "There's no conversation to reset yet -- your next message starts a new one."
        await self.session_store.clear_matching(lambda key: key == msg.session_key)
        model = self.session_store.get_model(msg.session_key)
        kept = f" (still using `{model}`)" if model else ""
        return f"Started a new conversation{kept} -- the previous one is no longer continued."

    async def _set_model_text(self, msg: Message, args_text: str, route: ResolvedRoute) -> str:
        """Handle `/model`, `/model <name>` and `/model reset`.

        Switching always drops the current session (see
        SessionStore.set_model), so the reply says so plainly rather than
        leaving the user to discover their conversation restarted.
        """

        args = args_text.split()
        current = self.session_store.get_model(msg.session_key)

        agent = self.agents.get(route.agent_name)
        if agent is not None and not agent.supports_model_override:
            # Refuse before touching anything: set_model would drop the
            # session for a switch this backend can't honour anyway.
            return (
                f"The '{route.agent_name}' agent used by this channel can't switch models -- "
                "it drives a terminal program that picks its own."
            )

        if not args:
            shown = f"`{current}`" if current else "the configured default"
            return (
                f"This conversation uses {shown}.\n"
                f"Switch with `/{self._MODEL_COMMAND} <name>` "
                f"(e.g. `opus`, `sonnet`, `haiku`, or a full model id), "
                f"or `/{self._MODEL_COMMAND} reset` to go back to the default.\n"
                "Switching starts a new conversation."
            )

        if len(args) > 1:
            return f"Usage: /{self._MODEL_COMMAND} [<name>|reset]  -- a model name has no spaces."

        requested = args[0]
        if requested in ("reset", "default"):
            if not current:
                return "This conversation already uses the configured default."
            await self.session_store.set_model(msg.session_key, "")
            return (
                f"Model override removed (was `{current}`); back to the configured default.\n"
                "Started a new conversation -- the previous one is no longer continued."
            )

        if requested == current:
            return f"This conversation already uses `{requested}`."

        await self.session_store.set_model(msg.session_key, requested)
        return (
            f"Model set to `{requested}` for this conversation.\n"
            "Started a new conversation -- the previous one is no longer continued."
        )

    async def _run_exec(self, command: str, work_dir: str) -> str:
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=work_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        output = stdout.decode("utf-8", errors="replace").strip()
        return output or f"(command exited with code {proc.returncode}, no output)"

    async def _queue_for_retry(
        self, agent_name: str, platform: Platform, msg: Message, retry_at: datetime
    ) -> None:
        self._rate_limit_backlog.setdefault(agent_name, []).append((platform, msg))
        await platform.reply(
            msg.reply_ctx,
            f"Usage limit reached for this agent -- your message has been queued "
            f"and will run automatically in about {_format_eta(retry_at)}.",
        )

    def _mark_rate_limited(self, agent_name: str, retry_at: datetime) -> None:
        timer = self._rate_limit_timers.get(agent_name)
        if timer is not None:
            timer.reschedule(retry_at)
            return
        timer = OneShotScheduler(retry_at, lambda: self._flush_backlog(agent_name))
        self._rate_limit_timers[agent_name] = timer
        timer.start()

    def _maybe_mark_rate_limited_from_usage(self, agent_name: str, event: Event) -> None:
        """Proactive signal: a successful turn's footer data already reports
        5h/7d usage at/over 100% -- prime the backlog now so the *next*
        message (on any channel routed to this agent) queues immediately
        instead of burning a call already known to be denied."""

        for pct, reset_in in (
            (event.rate_limit_5h_pct, event.rate_limit_5h_reset_in),
            (event.rate_limit_7d_pct, event.rate_limit_7d_reset_in),
        ):
            if pct is None or pct < 100 or not reset_in:
                continue
            delta = parse_relative_duration(reset_in)
            if delta is not None:
                self._mark_rate_limited(agent_name, datetime.now(timezone.utc) + delta)

    async def _flush_backlog(self, agent_name: str) -> None:
        self._rate_limit_timers.pop(agent_name, None)
        backlog = self._rate_limit_backlog.pop(agent_name, [])
        logger.info(
            "usage limit reset for agent=%s, replaying %d queued message(s)", agent_name, len(backlog)
        )
        for platform, msg in backlog:
            await self.on_message(platform, msg)

    async def clear_sessions(self, predicate: Callable[[str], bool]) -> None:
        """Reset every session_key matching predicate -- used by the daily-reset scheduler."""

        await self.session_store.clear_matching(predicate)
        logger.info("daily reset: cleared matching sessions")

    async def clear_all_sessions(self) -> None:
        """Reset every channel's conversation -- used by the daily-reset scheduler."""

        await self.clear_sessions(lambda _: True)

    async def shutdown(self) -> None:
        for _, task in list(self._output_watchers.values()):
            task.cancel()
        for timer in self._rate_limit_timers.values():
            await timer.stop()
        await self.session_store.close_all()
        for agent in self.agents.values():
            await agent.stop()
