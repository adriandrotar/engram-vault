from __future__ import annotations

import re
import stat
from datetime import datetime
from pathlib import Path

import pytest

from engram import ai, cli, config, doctor, filing, service, setup
from engram.ai import ModelError
from engram.bot import Engram
from engram.config import Settings
from engram.vault import Capture, Vault
from tests.fakes import OWNER, TOKEN, FakeModel, act, plan_json


def test_doctor_reports_setup_engines_and_install_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    (tmp_path / "notes").mkdir()
    config.save(tmp_path / "config", Settings(owner=OWNER, vault=tmp_path / "notes"), TOKEN)
    report, healthy = doctor.lines(tmp_path / "config", lambda key: "/usr/bin/x" if key != "ocr" else None)
    text = "\n".join(report)
    assert healthy and f"Telegram user {OWNER}" in text and "✓ FFmpeg" in text
    assert "✗ " in text and "not installed" in text and "downloads by itself" in text
    assert TOKEN.split(":")[1] not in text


def test_doctor_says_when_setup_is_missing(tmp_path: Path) -> None:
    report, healthy = doctor.lines(tmp_path / "nothing", lambda _key: "/usr/bin/x")
    assert not healthy and any("engram setup" in line for line in report)


def test_commands_reach_their_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    def noted(what: object) -> int:
        seen.append(what)
        return 0

    monkeypatch.setattr(setup, "main", noted)
    monkeypatch.setattr(service, "main", noted)
    monkeypatch.setattr(doctor, "main", lambda: noted("doctor"))
    assert cli.main(["setup", "--owner", "42", "--vault", "/v", "--no-input"]) == 0
    assert cli.main(["service", "remove"]) == 0 and cli.main(["doctor"]) == 0
    answers = seen[0]
    assert isinstance(answers, setup.Answers) and answers.owner == 42 and not answers.interactive
    assert seen[1:] == ["remove", "doctor"]


def test_run_without_setup_explains_instead_of_crashing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("ENGRAM_CONFIG_DIR", str(tmp_path))
    assert cli.main(["run"]) == 1
    assert "engram setup" in capsys.readouterr().err


def test_run_keeps_its_cache_and_incoming_files_private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    config.save(tmp_path / "config", Settings(owner=OWNER, vault=tmp_path / "notes"), TOKEN)
    monkeypatch.setenv("ENGRAM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    (tmp_path / "cache").mkdir(mode=0o755)  # one made before, open to others
    monkeypatch.setattr(Engram, "run_forever", lambda _self: None)
    assert cli.main(["run"]) == 0
    for folder in (tmp_path / "cache", tmp_path / "cache" / "incoming"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_an_unknown_command_is_refused() -> None:
    with pytest.raises(SystemExit):
        cli.main(["frobnicate"])


def test_doctor_lists_the_prefixes_and_flags_a_page_that_cant_be(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    notes = tmp_path / "notes"
    (notes / "Ideas.md").mkdir(parents=True)  # a folder where the page should be
    (notes / "Journal").write_text("a file where a folder should be")
    config.save(tmp_path / "config", Settings(owner=OWNER, vault=notes, rules=config.STARTER_RULES,
                                              morning_summary="08:00"), TOKEN)
    report, healthy = doctor.lines(tmp_path / "config", lambda _key: "/usr/bin/x")
    text = "\n".join(report)
    assert not healthy and "✓ prefix todo: → Tasks.md (task)" in text
    assert "✗ prefix idea: → Ideas.md is a folder" in text and "✗ prefix journal: → Journal/" in text
    assert "Journal is a file" in text and "✓ morning summary: 08:00" in text


def test_doctor_says_when_there_are_no_prefixes_and_no_summary(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    config.save(tmp_path / "config", Settings(owner=OWNER, vault=tmp_path / "notes", morning_summary="off"), TOKEN)
    report, healthy = doctor.lines(tmp_path / "config", lambda _key: "/usr/bin/x")
    assert healthy and any("prefixes: none" in line for line in report) and "· morning summary: off" in report


def test_doctor_names_a_bad_rule(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    config.save(tmp_path / "config", Settings(owner=OWNER, vault=tmp_path / "notes"), TOKEN)
    with (tmp_path / "config" / "config.toml").open("a") as extra:
        extra.write('todo = { page = "Tasks", style = "checkbox" }\n')
    report, healthy = doctor.lines(tmp_path / "config", lambda _key: "/usr/bin/x")
    assert not healthy and any(line.startswith("✗") and "todo" in line and "task, bullet, entry" in line
                               for line in report)


# ---------- AI filing ----------

KEY = "sk-test-not-real-0123456789abcdef"


def filing_config(tmp_path: Path, model: config.FilingModel | None, filing_at: str = "03:00") -> Path:
    (tmp_path / "notes").mkdir(exist_ok=True)
    config.save(tmp_path / "config", Settings(owner=OWNER, vault=tmp_path / "notes", model=model, filing=filing_at),
                TOKEN)
    return tmp_path / "config"


def report(folder: Path, reach: doctor.Reach) -> tuple[str, bool]:
    lines, healthy = doctor.lines(folder, lambda _key: "/usr/bin/x", reach)
    return "\n".join(lines), healthy


def test_doctor_checks_the_model_without_showing_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    folder = filing_config(tmp_path, config.FilingModel("claude", "claude-opus-5-5"))
    text, healthy = report(folder, lambda _m, _k: "never asked")
    assert not healthy and "✗ no API key for Claude" in text
    config.save_api_key(folder, KEY)
    seen: list[str | None] = []

    def reach(_model: config.FilingModel, key: str | None) -> str:
        seen.append(key)
        return "Claude knows claude-opus-5-5 and accepts the key"

    text, healthy = report(folder, reach)
    assert healthy and seen == [KEY] and KEY not in text
    assert "✓ AI filing: claude (claude-opus-5-5), each night at 03:00" in text and "(not shown)" in text
    assert "✓ model: Claude knows" in text and "· filing rules: none yet" in text


def test_doctor_warns_when_the_key_would_go_unencrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    folder = filing_config(tmp_path, config.FilingModel("openai", "some-model", "http://models.example:8000/v1"))
    config.save_api_key(folder, KEY)
    text, healthy = report(folder, lambda _m, _k: "models.example:8000 answers")
    assert healthy and "⚠ the API key goes to models.example:8000 over plain http://, unencrypted" in text
    filing_config(tmp_path, config.FilingModel("openai", "some-model", "http://localhost:1234/v1"))
    assert "unencrypted" not in report(folder, lambda _m, _k: "localhost:1234 answers")[0]


def test_doctor_warns_when_the_key_is_only_in_the_environment(tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv(config.KEY_ENV, KEY)
    folder = filing_config(tmp_path, config.FilingModel("claude", "claude-opus-5-5"))
    text, healthy = report(folder, lambda _m, _k: "Claude answers")
    assert healthy and f"✓ API key: from {config.KEY_ENV} (not shown)" in text and KEY not in text
    assert f"⚠ the background service (engram service install) doesn't see {config.KEY_ENV}: it reads " \
           f"{folder / config.KEY_FILE}, which holds no key" in text
    config.save_api_key(folder, "sk-an-older-key")
    assert "which holds a different key" in report(folder, lambda _m, _k: "")[0]
    config.save_api_key(folder, KEY)
    assert "doesn't see" not in report(folder, lambda _m, _k: "")[0]


def test_doctor_flags_a_model_it_cant_reach(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    folder = filing_config(tmp_path, config.FilingModel("ollama", "llama3.2", "http://localhost:11434"))

    def down(_m: config.FilingModel, _k: str | None) -> str:
        raise ModelError("couldn't reach Ollama at http://localhost:11434: Connection refused")

    text, healthy = report(folder, down)
    assert not healthy and "✗ model: couldn't reach Ollama" in text


def test_doctor_says_when_filing_is_off_or_set_without_a_model(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    text, healthy = report(filing_config(tmp_path, None, "off"), lambda _m, _k: "")
    assert healthy and "· AI filing: off" in text
    text, healthy = report(filing_config(tmp_path, None, "03:00"), lambda _m, _k: "")
    assert not healthy and "✗ filing is set to 03:00, but no model is chosen" in text


def filing_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """A set-up Engram with one capture in its inbox, and a stand-in model that files it to Ideas.md."""
    monkeypatch.setenv("ENGRAM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    filing_config(tmp_path, config.FilingModel("ollama", "fake", "http://localhost:11434"))
    notes = tmp_path / "notes"
    (notes / "Ideas.md").write_text("- an idea\n")
    vault = Vault(notes, "inbox", "engram/sources", "engram/attachments", "wikilink")
    note = vault.save_note(Capture("thought", "a heatmap", "a heatmap of deaths"), datetime.now().astimezone(), [])
    path = note.relative_to(notes).as_posix()
    answer = plan_json((path, [act("append", "Ideas.md", text="- a heatmap of deaths", reason="an idea")]))
    monkeypatch.setattr(ai, "make", lambda _m, _k: FakeModel([answer]))
    return notes, path


def test_a_dry_run_shows_the_plan_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    notes, path = filing_world(tmp_path, monkeypatch)
    before = sorted(p.relative_to(notes).as_posix() for p in notes.rglob("*"))
    assert cli.main(["file", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"{path}  “a heatmap”" in out and "→ append to Ideas.md" in out and "nothing was written" in out
    assert sorted(p.relative_to(notes).as_posix() for p in notes.rglob("*")) == before
    assert (notes / "Ideas.md").read_text() == "- an idea\n"


def test_file_then_undo_from_the_command_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    notes, path = filing_world(tmp_path, monkeypatch)
    assert cli.main(["file"]) == 0
    assert "✓ Filed 1 of 1 notes" in capsys.readouterr().out
    assert (notes / "Ideas.md").read_text() == "- an idea\n- a heatmap of deaths\n" and not (notes / path).exists()
    assert cli.main(["undo"]) == 0
    assert "Undid the filing run" in capsys.readouterr().out
    assert (notes / "Ideas.md").read_text() == "- an idea\n" and (notes / path).exists()
    assert cli.main(["undo"]) == 1 and "no filing run to undo" in capsys.readouterr().err


def test_a_run_folder_that_cant_be_read_is_named_not_a_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                 capsys: pytest.CaptureFixture[str]) -> None:
    notes, path = filing_world(tmp_path, monkeypatch)
    run = tmp_path / "cache" / filing.STATE_FOLDER / filing.RUNS_FOLDER / "20261130-030000-000000"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text("")
    assert cli.main(["undo"]) == 1
    assert f"✗ there's no filing run to undo; the filing run in {run} was skipped" in capsys.readouterr().err
    assert cli.main(["file"]) == 0
    out = capsys.readouterr().out
    assert f"· the filing run in {run} was skipped" in out and "✓ Filed 1 of 1 notes" in out
    assert cli.main(["undo"]) == 0
    assert f"the filing run in {run} was skipped" in capsys.readouterr().out and (notes / path).exists()


def test_file_without_a_model_explains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("ENGRAM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    filing_config(tmp_path, None, "off")
    vault = Vault(tmp_path / "notes", "inbox", "engram/sources", "engram/attachments", "wikilink")
    vault.save_note(Capture("thought", "x", "x"), datetime.now().astimezone(), [])
    assert cli.main(["file"]) == 1 and "engram setup" in capsys.readouterr().err
    assert cli.main(["file", "--dry-run"]) == 1


def test_doctor_says_a_dated_page_is_todays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    (tmp_path / "notes").mkdir()
    config.save(tmp_path / "config", Settings(owner=OWNER, vault=tmp_path / "notes", rules=config.STARTER_RULES),
                TOKEN)
    text = "\n".join(doctor.lines(tmp_path / "config", lambda _key: "/usr/bin/x")[0])
    assert re.search(r"✓ prefix journal: → Journal/\d{4}-\d\d-\d\d\.md today \(entry\)", text)
    assert "✓ prefix todo: → Tasks.md (task)" in text
