#!/usr/bin/env python3
"""Validate a pocketagent.toml before running it.

Usage: <pocketagent venv>/bin/python check_config.py path/to/pocketagent.toml

Run it with the Python that has pocketagent installed, so the config is also
checked by pocketagent's own loader. Prints ERROR / WARN / OK lines and exits
1 if there's any ERROR. Never prints token values.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tomllib
from pathlib import Path

PLATFORM_TOKENS = {
    "discord": ["token"],
    "telegram": ["token"],
    "slack": ["bot_token", "app_token"],
}
TOKEN_PREFIX = {"bot_token": "xoxb-", "app_token": "xapp-"}
AGENT_DEFAULT_COMMAND = {"claude_code": "claude", "codex": "codex"}
KNOWN_AGENT_TYPES = {"claude_code", "codex", "tmux"}


class Report:
    def __init__(self) -> None:
        self.errors = 0

    def error(self, text: str) -> None:
        self.errors += 1
        print(f"ERROR  {text}")

    def warn(self, text: str) -> None:
        print(f"WARN   {text}")

    def ok(self, text: str) -> None:
        print(f"OK     {text}")


def _nearest_existing(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def check(config_path: Path) -> int:
    r = Report()
    if not config_path.is_file():
        r.error(f"{config_path} does not exist")
        return 1

    mode = config_path.stat().st_mode
    if mode & (stat.S_IRGRP | stat.S_IROTH):
        r.warn(f"{config_path} is readable by other users; run: chmod 600 '{config_path}'")

    try:
        data = tomllib.loads(config_path.read_text())
    except tomllib.TOMLDecodeError as exc:
        r.error(f"not valid TOML: {exc}")
        return 1

    agents = data.get("agents", {})
    agent_types: dict[str, str] = {}
    for name, opts in agents.items():
        kind = opts.get("type", name)
        agent_types[name] = kind
        if kind not in KNOWN_AGENT_TYPES:
            r.error(f"[agents.{name}]: unknown agent type '{kind}'")
            continue
        if kind == "tmux":
            if not shutil.which("tmux"):
                r.error(f"[agents.{name}]: tmux is not installed")
            continue
        command = opts.get("command", AGENT_DEFAULT_COMMAND[kind])
        found = shutil.which(os.path.expanduser(command))
        if found:
            r.ok(f"[agents.{name}]: {command} -> {found}")
        else:
            r.error(f"[agents.{name}]: command '{command}' not found on PATH; install it or use an absolute path")
        if kind == "claude_code" and opts.get("permission_mode") == "bypassPermissions":
            r.warn(f"[agents.{name}]: permission_mode = bypassPermissions lets the agent run anything without asking")

    platforms = data.get("platforms", {})
    if not platforms:
        r.error("no [platforms.*] section; add at least one of discord, telegram, slack")
    has_shell_passthrough = any(
        isinstance(c, dict) and c.get("exec") == "" for c in data.get("commands", {}).values()
    )

    for name, opts in platforms.items():
        where = f"[platforms.{name}]"
        if name not in PLATFORM_TOKENS:
            r.error(f"{where}: unknown platform (expected discord, telegram, or slack)")
            continue
        for key in PLATFORM_TOKENS[name]:
            value = str(opts.get(key, ""))
            if not value or value.startswith("PUT_YOUR_"):
                r.error(f"{where}: {key} is not set")
            elif key in TOKEN_PREFIX and not value.startswith(TOKEN_PREFIX[key]):
                r.error(f"{where}: {key} should start with {TOKEN_PREFIX[key]}")
            else:
                r.ok(f"{where}: {key} is set")

        default_agent = opts.get("default_agent")
        if not default_agent:
            r.error(f"{where}: default_agent is required")
        elif default_agent not in agents:
            r.error(f"{where}: default_agent '{default_agent}' has no [agents.{default_agent}] section")
        for channel_id, ch in opts.get("channels", {}).items():
            agent = ch.get("agent")
            if agent and agent not in agents:
                r.error(f"{where}.channels.\"{channel_id}\": agent '{agent}' has no [agents.{agent}] section")

        base_dir = opts.get("base_dir")
        if not base_dir:
            r.error(f"{where}: base_dir is required")
        else:
            target = Path(os.path.expanduser(base_dir))
            parent = _nearest_existing(target)
            if not os.access(parent, os.W_OK):
                r.error(f"{where}: base_dir {target} can't be created ({parent} is not writable)")

        if not str(opts.get("allow_from", "")).strip():
            r.warn(f"{where}: allow_from is empty, so anyone who can message the bot can drive the agent")
            if has_shell_passthrough:
                r.error(f"{where}: a [commands.*] with exec = \"\" gives raw shell access; set allow_from first")

    state_dir = Path(os.path.expanduser(data.get("state_dir", "~/.pocketagent")))
    if not os.access(_nearest_existing(state_dir), os.W_OK):
        r.error(f"state_dir {state_dir} is not writable")

    tasks_file = config_path.parent / "scheduled_tasks.toml"
    if tasks_file.exists():
        try:
            tomllib.loads(tasks_file.read_text())
            r.ok(f"{tasks_file.name} parses")
        except tomllib.TOMLDecodeError as exc:
            r.error(f"{tasks_file}: not valid TOML: {exc}")

    # Finally, pocketagent's own loader catches anything the checks above don't
    # (bad cron expressions, command definitions, etc.).
    try:
        from pocketagent.config import build_agents, load_config
    except ImportError:
        r.warn("pocketagent isn't importable from this Python; run this script with the venv's python for a full check")
    else:
        try:
            config = load_config(config_path)
            build_agents(config.agent_options)
            r.ok("pocketagent's loader accepts the config")
        except Exception as exc:  # report whatever the loader rejects
            r.error(f"pocketagent rejected the config: {exc}")

    print()
    print("Config looks good." if r.errors == 0 else f"{r.errors} error(s) to fix.")
    return 1 if r.errors else 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__.strip())
        sys.exit(2)
    sys.exit(check(Path(os.path.expanduser(sys.argv[1]))))
