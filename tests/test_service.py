from __future__ import annotations

import plistlib
import stat
from collections.abc import Sequence
from pathlib import Path

import pytest

from engram import service
from engram.service import ServiceError, install, plan, remove

PYTHON = "/home/ada/My Apps/engram/.venv/bin/python"


class Runner:
    def __init__(self, failing: str) -> None:
        self.commands: list[list[str]] = []
        self.failing = failing

    def __call__(self, command: Sequence[str]) -> int:
        self.commands.append(list(command))
        return 1 if self.failing and self.failing in command else 0


def test_a_mac_gets_a_launchd_agent_that_restarts_and_logs(tmp_path: Path) -> None:
    mac = plan(tmp_path, tmp_path / ".config", PYTHON, {"PATH": "/opt/homebrew/bin:/usr/bin"}, mac=True, uid=501)
    loaded = plistlib.loads(mac.content)
    assert mac.file == tmp_path / "Library" / "LaunchAgents" / f"{service.LABEL}.plist"
    assert loaded["ProgramArguments"] == [PYTHON, "-m", "engram", "run"]
    assert loaded["KeepAlive"] is True and loaded["RunAtLoad"] is True
    assert loaded["EnvironmentVariables"]["PATH"] == "/opt/homebrew/bin:/usr/bin"
    assert loaded["StandardErrorPath"] == str(tmp_path / "Library" / "Logs" / "engram" / "engram.log")
    assert mac.start == [["launchctl", "bootstrap", "gui/501", str(mac.file)]]


def test_linux_gets_a_systemd_user_unit_with_quoted_paths(tmp_path: Path) -> None:
    linux = plan(tmp_path, tmp_path / ".config", PYTHON, {"ENGRAM_CONFIG_DIR": "/srv/engram 100%"}, mac=False, uid=1000)
    unit = linux.content.decode()
    assert linux.file == tmp_path / ".config" / "systemd" / "user" / "engram.service"
    assert f'ExecStart="{PYTHON}" -m engram run' in unit
    assert 'Environment="ENGRAM_CONFIG_DIR=/srv/engram 100%%"' in unit
    assert "Restart=always" in unit and "WantedBy=default.target" in unit
    assert ["systemctl", "--user", "enable", "--now", "engram.service"] in linux.start


def test_install_writes_the_file_and_starts_it(tmp_path: Path) -> None:
    linux = plan(tmp_path, tmp_path / ".config", PYTHON, {}, mac=False, uid=1000)
    runner = Runner("")
    message = install(linux, runner)
    assert linux.file.read_bytes() == linux.content and "journalctl" in message
    assert runner.commands[0][:3] == ["systemctl", "--user", "disable"]  # an earlier install is stopped first
    assert runner.commands[-1] == ["systemctl", "--user", "enable", "--now", "engram.service"]
    assert not list(linux.file.parent.glob(".*"))


def test_a_mac_install_makes_the_log_folder_private(tmp_path: Path) -> None:
    mac = plan(tmp_path, tmp_path / ".config", PYTHON, {}, mac=True, uid=501)
    install(mac, Runner(""))
    logs = tmp_path / "Library" / "Logs" / "engram"
    assert logs.is_dir() and stat.S_IMODE(logs.stat().st_mode) == 0o700
    assert stat.S_IMODE(mac.file.parent.stat().st_mode) != 0o700  # LaunchAgents itself is left as it is
    logs.chmod(0o755)  # a log folder from an earlier install is made private too
    install(mac, Runner(""))
    assert stat.S_IMODE(logs.stat().st_mode) == 0o700


def test_a_failed_start_is_reported(tmp_path: Path) -> None:
    mac = plan(tmp_path, tmp_path / ".config", PYTHON, {}, mac=True, uid=501)
    with pytest.raises(ServiceError, match="bootstrap"):
        install(mac, Runner("bootstrap"))


def test_remove_stops_it_and_deletes_only_the_service_file(tmp_path: Path) -> None:
    linux = plan(tmp_path, tmp_path / ".config", PYTHON, {}, mac=False, uid=1000)
    assert "nothing to remove" in remove(linux, Runner(""))
    install(linux, Runner(""))
    runner = Runner("")
    assert "removed" in remove(linux, runner) and not linux.file.exists()
    assert runner.commands == [["systemctl", "--user", "disable", "--now", "engram.service"],
                               ["systemctl", "--user", "daemon-reload"]]
