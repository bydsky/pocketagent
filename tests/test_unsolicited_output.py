"""Turns an agent starts on its own (e.g. Claude Code waking when a background
task finishes) must be delivered as their own message, not mistaken for the
reply to the next inbound message -- which used to shift every later reply
back by one."""

import asyncio
from typing import AsyncIterator

from pocketagent.core.agent import Agent, AgentSession
from pocketagent.core.commands import CommandRegistry
from pocketagent.core.engine import Engine
from pocketagent.core.router import Router
from pocketagent.core.session_store import SessionStore
from pocketagent.core.types import Event, EventType, Message
from pocketagent.core.workspace import WorkspaceManager

from tests.test_engine import _FakePlatform


class _QueuedSession(AgentSession):
    """Mimics claude_code: one stdout queue, read only when someone iterates events()."""

    may_emit_unsolicited = True

    def __init__(self):
        self.queue: asyncio.Queue[Event] = asyncio.Queue()
        self.ready = asyncio.Event()
        self.sent: list[str] = []

    def emit_turn(self, text: str) -> None:
        self.queue.put_nowait(Event(type=EventType.TEXT, content=text))
        self.queue.put_nowait(Event(type=EventType.RESULT, done=True))
        self.ready.set()

    async def send(self, prompt, images=(), files=()):
        self.sent.append(prompt)
        self.emit_turn(f"reply to {prompt}")

    async def events(self) -> AsyncIterator[Event]:
        while True:
            event = await self.queue.get()
            yield event
            if event.done:
                return

    def has_buffered_output(self) -> bool:
        return not self.queue.empty()

    async def wait_for_output(self) -> None:
        while self.queue.empty():
            self.ready.clear()
            await self.ready.wait()

    def alive(self) -> bool:
        return True

    async def close(self) -> None:
        pass


class _QueuedAgent(Agent):
    name = "fake"

    def __init__(self):
        self.session = _QueuedSession()

    async def start_session(self, session_id, work_dir, platform_system_prompt="", show_footer=False, model=""):
        return self.session


def _engine(tmp_path) -> tuple[Engine, _QueuedAgent]:
    agent = _QueuedAgent()
    router = Router(default_agent="fake", workspace=WorkspaceManager(tmp_path / "ws"))
    engine = Engine(
        agents={"fake": agent},
        routers={"fake": router},
        session_store=SessionStore(tmp_path / "sessions.json"),
        commands=CommandRegistry(),
    )
    return engine, agent


def _msg(content: str) -> Message:
    return Message(
        session_key="fake:1:1", platform="fake", channel_id="1", user_id="1", user_name="u", content=content
    )


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def test_unsolicited_turn_is_posted_promptly(tmp_path):
    engine, agent = _engine(tmp_path)
    platform = _FakePlatform()

    await engine.on_message(platform, _msg("one"))
    assert platform.replies == ["reply to one"]

    agent.session.emit_turn("background task finished")
    await _settle()
    assert platform.replies == ["reply to one", "background task finished"]

    await engine.on_message(platform, _msg("two"))
    assert platform.replies[-1] == "reply to two"
    await engine.shutdown()


async def test_buffered_turn_is_not_taken_as_next_reply(tmp_path):
    engine, agent = _engine(tmp_path)
    platform = _FakePlatform()
    await engine.on_message(platform, _msg("one"))

    # Output lands with the watcher not yet run: the next message must still
    # get its own reply, with the stale turn delivered separately before it.
    agent.session.emit_turn("stale")
    await engine.on_message(platform, _msg("two"))
    assert platform.replies == ["reply to one", "stale", "reply to two"]

    await engine.on_message(platform, _msg("three"))
    assert platform.replies[-1] == "reply to three"
    await engine.shutdown()


async def test_watcher_ignores_output_of_in_flight_turn(tmp_path):
    engine, agent = _engine(tmp_path)
    platform = _FakePlatform()
    for text in ("one", "two", "three"):
        await engine.on_message(platform, _msg(text))
        await _settle()
    assert platform.replies == ["reply to one", "reply to two", "reply to three"]
    await engine.shutdown()


async def test_unsolicited_turn_posts_to_channel_ctx_not_stale_reply_ctx(tmp_path):
    engine, agent = _engine(tmp_path)
    targets: list[object] = []

    class _ChannelPlatform(_FakePlatform):
        async def make_channel_ctx(self, channel_id):
            return f"channel:{channel_id}"

        async def send(self, reply_ctx, content):
            targets.append(reply_ctx)
            await super().send(reply_ctx, content)

    platform = _ChannelPlatform()
    msg = _msg("one")
    msg.reply_ctx = "expired-interaction"
    await engine.on_message(platform, msg)

    agent.session.emit_turn("later")
    await _settle()
    assert platform.replies[-1] == "later"
    assert targets == ["channel:1"]
    await engine.shutdown()
