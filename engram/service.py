"""`engram service install|remove`: keep Engram running in the background, started again after a crash or restart.

On a Mac it is a launchd agent (~/Library/LaunchAgents), logging to ~/Library/Logs/engram/engram.log. On Linux it is
a systemd user service (~/.config/systemd/user), logging to the journal: `journalctl --user -u engram -f`.
Both run `python -m engram run` with the Python Engram is installed in, so the venv is used.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from engram.config import MAC, private_folder

LABEL = "io.github.adriandrotar.engram-vault"
UNIT = "engram.service"
PASSED_ON = ("ENGRAM_CONFIG_DIR", "ENGRAM_CACHE", "PATH")  # what the service keeps from the shell that installed it

Runner = Callable[[Sequence[str]], int]


class ServiceError(Exception):
    """The service couldn't be installed or removed; the message says why."""


@dataclass(frozen=True)
class Plan:
    file: Path
    content: bytes
    start: list[list[str]]  # commands that (re)start it, in order
    stop: list[list[str]]  # commands that stop it; failures are fine (it may not be running)
    log_hint: str
    folders: list[Path]  # made before it starts (a log folder)


def environment() -> dict[str, str]:
    return {key: os.environ[key] for key in PASSED_ON if os.environ.get(key)}


def launchd_plist(python: str, env: dict[str, str], log_file: Path) -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "engram", "run"],
        "EnvironmentVariables": {**env, "PYTHONUNBUFFERED": "1"},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "StandardOutPath": str(log_file),
        "StandardErrorPath": str(log_file),
    })


def quoted(value: str) -> str:
    """A value for a systemd unit line, in double quotes (paths may hold spaces)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def systemd_unit(python: str, env: dict[str, str]) -> bytes:
    lines = [
        "[Unit]",
        "Description=Engram: saves what you send your Telegram bot into your notes vault",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        f"ExecStart={quoted(python)} -m engram run",
        *(f"Environment={quoted(f'{key}={value}')}" for key, value in {**env, "PYTHONUNBUFFERED": "1"}.items()),
        "Restart=always",
        "RestartSec=10",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines).encode()


def plan(home: Path, config_home: Path, python: str, env: dict[str, str], mac: bool, uid: int) -> Plan:
    if mac:
        plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        log_file = home / "Library" / "Logs" / "engram" / "engram.log"
        domain = f"gui/{uid}"
        return Plan(plist, launchd_plist(python, env, log_file),
                    start=[["launchctl", "bootstrap", domain, str(plist)]],
                    stop=[["launchctl", "bootout", f"{domain}/{LABEL}"]],
                    log_hint=f"Its log: {log_file}", folders=[log_file.parent])
    unit = config_home / "systemd" / "user" / UNIT
    return Plan(unit, systemd_unit(python, env),
                start=[["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", UNIT]],
                stop=[["systemctl", "--user", "disable", "--now", UNIT]],
                log_hint="Its log: journalctl --user -u engram -f\n"
                         "To keep it running while you're logged out: sudo loginctl enable-linger $USER",
                folders=[])


def run_command(command: Sequence[str]) -> int:
    try:
        return subprocess.run(list(command), check=False, capture_output=True, timeout=60).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 127


def install(service: Plan, runner: Runner) -> str:
    for command in service.stop:  # an earlier install is replaced, so a moved venv or changed PATH takes effect
        runner(command)
    service.file.parent.mkdir(parents=True, exist_ok=True)
    for folder in service.folders:  # its log: what you sent shows up in it
        private_folder(folder)
    temporary = service.file.with_name(f".{service.file.name}.tmp")
    temporary.write_bytes(service.content)
    temporary.replace(service.file)
    for command in service.start:
        if runner(command) != 0:
            raise ServiceError(f"`{' '.join(command)}` failed; the service file is at {service.file}")
    return f"✓ Engram runs in the background now, and starts again after a restart.\n{service.log_hint}"


def remove(service: Plan, runner: Runner) -> str:
    for command in service.stop:
        runner(command)
    if not service.file.exists():
        return "Engram wasn't installed as a service; nothing to remove."
    service.file.unlink()
    for command in service.start[:-1]:  # systemd: forget the removed unit
        runner(command)
    return "✓ The background service is stopped and removed. Your settings and notes are untouched."


def main(action: str) -> int:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    service = plan(Path.home(), config_home, sys.executable, environment(), MAC, os.getuid())
    try:
        print(install(service, run_command) if action == "install" else remove(service, run_command))
    except (ServiceError, OSError) as error:
        print(f"✗ {error}", file=sys.stderr)
        return 1
    return 0
