"""`engram doctor`: what's set up, what's installed, what's missing, and the line that installs it."""
from __future__ import annotations

import os
import platform
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path

from engram import ai, config, engines, filing, models
from engram.ai import ModelError
from engram.config import MAC, ConfigError, FilingModel, Settings

Reach = Callable[[FilingModel, "str | None"], str]


def reach(model: FilingModel, key: str | None) -> str:
    """Whether the model can be reached (a request that costs nothing): a short line, or ModelError."""
    return ai.make(model, key).check()


def filing_lines(settings: Settings, folder: Path, check: Reach) -> list[str]:
    """The filing model, where its key comes from (never the key), whether it answers, and the rules page."""
    at = config.clock_time(settings.filing, "filing")
    model = settings.model
    if model is None:
        if at is not None:
            return [f"✗ filing is set to {at:%H:%M}, but no model is chosen: run engram setup, or set "
                    'filing = "off" in config.toml']
        return ["· AI filing: off (engram setup can choose a model: Claude, an OpenAI-compatible API or Ollama)"]
    when = f"each night at {at:%H:%M}" if at else 'only when asked (/file, engram file); filing = "03:00" for nightly'
    out = [f"✓ AI filing: {ai.label_of(model)}, {when}"]
    key = config.load_api_key(folder)
    if key:
        where = config.KEY_ENV if os.environ.get(config.KEY_ENV, "").strip() else str(folder / config.KEY_FILE)
        out.append(f"✓ API key: from {where} (not shown)")
        if where == config.KEY_ENV and config.stored_api_key(folder) != key:
            held = "a different key" if config.stored_api_key(folder) else "no key"
            out.append(f"⚠ the background service (engram service install) doesn't see {config.KEY_ENV}: it reads "
                       f"{folder / config.KEY_FILE}, which holds {held}, so its filing would fail. Run engram setup "
                       "in a terminal and say yes when it offers to keep the key")
    elif model.provider == "claude":
        return [*out, f"✗ no API key for Claude: run engram setup, or set {config.KEY_ENV}"]
    elif model.provider == "openai":
        out.append("· no API key (fine for a local server such as LM Studio)")
    if model.provider != "ollama" and ai.unencrypted_key(model.url, key):  # Ollama is never sent a key
        out.append(ai.unencrypted_warning(model))
    try:
        out.append(f"✓ model: {check(model, key)}")
    except ModelError as error:
        out.append(f"✗ model: {error}")
    page = settings.vault / filing.RULES_PAGE
    out.append(f"✓ filing rules: {page}" if page.is_file() else
               f"· filing rules: none yet; write how you'd like things filed in {page}")
    return out


def rule_lines(settings: Settings, today: date) -> list[str]:
    """Each prefix and the page it writes to today. A page that's a folder, or a page inside a file, is flagged:
    lines for it would go to the inbox instead."""
    if not settings.rules:
        return ["· prefixes: none, so every capture goes to the inbox (add some under [prefixes] in config.toml)"]
    out: list[str] = []
    for rule in settings.rules:
        page = config.page_file(rule.page, today)
        target = settings.vault / page
        folders = [p for p in target.parents if settings.vault in p.parents]  # the page's folders in the vault
        blocked = next((p for p in folders if p.exists() and not p.is_dir()), None)
        if target.is_dir():
            out.append(f"✗ prefix {rule.prefix}: → {page} is a folder, not a page; change its page in config.toml")
        elif blocked is not None:
            out.append(f"✗ prefix {rule.prefix}: → {page}: {blocked.relative_to(settings.vault)} is a file, not a "
                       "folder; change its page in config.toml")
        else:
            today_note = " today" if page != config.page_pattern(rule.page) else ""
            out.append(f"✓ prefix {rule.prefix}: → {page}{today_note} ({rule.style})")
    return out


def lines(folder: Path, find: Callable[[str], str | None], check: Reach = reach) -> tuple[list[str], bool]:
    """The report, line by line, and whether everything needed to run is in place."""
    out = [f"Engram on {platform.system()} {platform.machine()}, Python {platform.python_version()}", ""]
    healthy = True
    try:
        settings = config.load(folder)
        config.load_token(folder)
        config.check_vault(settings)
        out.append(f"✓ settings: {folder / config.CONFIG_FILE}")
        out.append(f"✓ vault: {settings.vault} (captures go to {settings.inbox}/)")
        out.append(f"✓ owner: Telegram user {settings.owner}")
        rules = rule_lines(settings, date.today())
        healthy = healthy and not any(line.startswith("✗") for line in rules)
        at = config.clock_time(settings.morning_summary)
        out += rules + [f"✓ morning summary: {at:%H:%M}, this computer's time" if at else "· morning summary: off"]
        filed = filing_lines(settings, folder, check)
        healthy = healthy and not any(line.startswith("✗") for line in filed)
        out += filed
    except ConfigError as error:
        out.append(f"✗ {error}")
        healthy = False
    out.append("")
    missing: list[str] = []
    for key, engine in engines.ENGINES.items():
        found = find(key)
        if found:
            out.append(f"✓ {engine.name} ({engine.does}): {found}")
        else:
            out.append(f"✗ {engine.name} ({engine.does}): not installed. {engine.install()}")
            missing.append(key)
    speech = find("speech")
    model = models.MODELS["whisper-cpp" if speech and speech.endswith("whisper-cli") else "faster-whisper"]
    if models.ready(model):
        out.append(f"✓ speech model: {models.path_of(model)}")
    else:
        out.append(f"· speech model: downloads by itself with the first voice note ({model.megabytes()} MB)")
    if missing:
        out += ["", "Engram runs without these; a capture that needs one is still saved, with a line saying what "
                    "was missing."]
    if MAC:
        out += ["", "On a Mac, if your vault is in Documents, Desktop or iCloud Drive, the background service may "
                    "need Full Disk Access for this Python: " + str(Path(sys.executable).resolve())]
    return out, healthy


def main() -> int:
    report, healthy = lines(config.config_dir(), engines.find)
    print("\n".join(report))
    return 0 if healthy else 1
