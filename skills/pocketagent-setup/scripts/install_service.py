#!/usr/bin/env python3
"""Install pocketagent as a per-user background service.

Linux: a systemd user unit (~/.config/systemd/user/pocketagent.service).
macOS: a launchd agent (~/Library/LaunchAgents/io.pocketagent.plist).

Without --write it only prints what it would install and the commands it
would run. With --write it writes the file and enables/starts the service.

  python3 install_service.py --pocketagent <path to pocketagent binary> \\
      --config ~/.config/pocketagent/pocketagent.toml [--write]
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

LABEL = "io.pocketagent"


def service_path(binary: Path) -> str:
    """PATH for the service: the venv's bin, wherever claude/codex/tmux live, then system dirs."""

    dirs: list[str] = [str(binary.parent)]
    for tool in ("claude", "codex", "tmux", "node"):
        found = shutil.which(tool)
        if found:
            dirs.append(str(Path(found).parent))
    dirs += ["/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin"]
    seen: list[str] = []
    for d in dirs:
        if d not in seen:
            seen.append(d)
    return ":".join(seen)


def systemd_unit(binary: Path, config: Path, path_env: str) -> str:
    return f"""[Unit]
Description=pocketagent - chat-to-coding-agent bridge
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart="{binary}" run -c "{config}"
WorkingDirectory={config.parent}
Restart=on-failure
RestartSec=10
Environment="PATH={path_env}"

[Install]
WantedBy=default.target
"""


def launchd_plist(binary: Path, config: Path, path_env: str) -> str:
    log = Path.home() / "Library/Logs/pocketagent.log"
    e = lambda v: escape(str(v))  # noqa: E731
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{e(binary)}</string>
    <string>run</string>
    <string>-c</string>
    <string>{e(config)}</string>
  </array>
  <key>WorkingDirectory</key><string>{e(config.parent)}</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>{e(path_env)}</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>StandardOutPath</key><string>{e(log)}</string>
  <key>StandardErrorPath</key><string>{e(log)}</string>
</dict>
</plist>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pocketagent", required=True, help="path to the pocketagent executable")
    parser.add_argument("--config", required=True, help="path to pocketagent.toml")
    parser.add_argument("--write", action="store_true", help="actually install and start the service")
    args = parser.parse_args()

    binary = Path(os.path.expanduser(args.pocketagent)).absolute()
    config = Path(os.path.expanduser(args.config)).absolute()
    if not binary.is_file():
        print(f"pocketagent binary not found: {binary}", file=sys.stderr)
        return 1
    if not config.is_file():
        print(f"config not found: {config}", file=sys.stderr)
        return 1
    path_env = service_path(binary)
    if not shutil.which("claude") and not shutil.which("codex"):
        print("note: neither claude nor codex is on PATH right now; the service won't find them either.")

    system = platform.system()
    if system == "Linux":
        if not shutil.which("systemctl"):
            print("systemd not found; run pocketagent under your own process manager instead.", file=sys.stderr)
            return 1
        target = Path.home() / ".config/systemd/user/pocketagent.service"
        content = systemd_unit(binary, config, path_env)
        commands = [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", "pocketagent"],
        ]
        after = [
            "Check it:   systemctl --user status pocketagent",
            "Logs:       journalctl --user -u pocketagent -f",
            f"Keep it running after logout (may need sudo):  loginctl enable-linger {os.environ.get('USER', '$USER')}",
        ]
    elif system == "Darwin":
        target = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
        content = launchd_plist(binary, config, path_env)
        domain = f"gui/{os.getuid()}"
        commands = [
            ["launchctl", "bootout", domain, str(target)],  # ignore failure: not loaded yet
            ["launchctl", "bootstrap", domain, str(target)],
        ]
        after = [
            f"Check it:   launchctl print {domain}/{LABEL}",
            "Logs:       tail -f ~/Library/Logs/pocketagent.log",
        ]
    else:
        print(f"unsupported OS: {system}", file=sys.stderr)
        return 1

    print(f"# {target}")
    print(content)
    if target.exists():
        print(f"note: {target} already exists and would be overwritten.")

    if not args.write:
        print("Would run:")
        for cmd in commands:
            print("  " + " ".join(cmd))
        print("\nRerun with --write to install.")
        return 0

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    print(f"wrote {target}")
    for cmd in commands:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0 and cmd[1] != "bootout":
            print(f"failed: {' '.join(cmd)}\n{result.stderr.strip()}", file=sys.stderr)
            return 1
    print("service installed and started.")
    for line in after:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
