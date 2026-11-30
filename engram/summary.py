"""The morning summary: once a day the bot tells its owner what came in since the last one (normally, yesterday).

Engram notes each capture in a small log in its cache folder (not in the vault: it's Engram's bookkeeping, not your
notes), one JSON line per capture: when, what kind, its title, the page a prefix sent it to, and anything that went
wrong. Each morning, at the time set in the config, it sends a summary of everything in that log from before today,
then keeps only today's. So after a weekend with the computer off, Monday's summary covers Friday onwards. Nothing
captured sends nothing.

The day it last sent one is kept beside the log, so a restart never sends it twice, and a computer that was off (or
asleep) at that time sends it as soon as Engram is running again that day. Times are this computer's local time; in
Docker, set TZ.
"""
from __future__ import annotations

import json
import logging
import os
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from engram.capture import esc, shown

LOG_FILE, SENT_FILE = "captures.jsonl", "summary-sent"
TITLE_CHARS, MESSAGE_CHARS = 80, 3800  # Telegram's limit is 4096 characters a message
MORE = 24  # room kept for an "…and 12 more" line
ICONS = {"thought": "💭", "article": "📰", "youtube": "▶️", "x-post": "𝕏", "link": "🔗", "voice": "🎙",
         "audio": "🎧", "image": "🖼", "file": "📎"}
NAMES = {"thought": ("thought", "thoughts"), "article": ("article", "articles"), "youtube": ("video", "videos"),
         "x-post": ("X post", "X posts"), "link": ("link", "links"), "voice": ("voice note", "voice notes"),
         "audio": ("audio file", "audio files"), "image": ("image", "images"), "file": ("file", "files")}
log = logging.getLogger("engram")


@dataclass(frozen=True)
class Entry:
    when: datetime  # when it was sent, with its UTC offset
    kind: str  # thought, article, voice…; for a lost one, what it was: "message", "file", "voice"…
    title: str
    page: str  # the page a prefix sent it to, inside the vault; "" for the inbox
    problem: str = ""  # what went wrong, if anything
    lost: bool = False  # True when nothing could be saved at all


def record(path: Path, entry: Entry) -> None:
    """Add one capture to the log (created readable only by you: it holds your titles)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = {**asdict(entry), "when": entry.when.isoformat(timespec="seconds"),
              "title": entry.title[:200], "problem": entry.problem[:200]}
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(fields, ensure_ascii=False) + "\n")


def entry_of(line: str) -> Entry | None:
    """One line of the log, or None if it isn't a whole, well-formed entry (a line cut off by a crash)."""
    try:
        data = json.loads(line)
        return Entry(datetime.fromisoformat(data["when"]), str(data["kind"]), str(data["title"]), str(data["page"]),
                     str(data.get("problem") or ""), bool(data.get("lost")))
    except (ValueError, KeyError, TypeError):
        return None


def read(path: Path) -> list[Entry]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    return [entry for line in text.splitlines() if line.strip() and (entry := entry_of(line)) is not None]


def local_day(entry: Entry) -> date:
    return entry.when.astimezone().date()


def keep_from(path: Path, day: date) -> None:
    """Forget what came before `day`: the log only ever holds what a summary still needs."""
    kept = [line for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if (entry := entry_of(line)) is not None and local_day(entry) >= day] if path.exists() else []
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write("".join(f"{line}\n" for line in kept))
    temporary.replace(path)


def last_sent(path: Path) -> date | None:
    try:
        return date.fromisoformat(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def mark_sent(path: Path, day: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(day.isoformat(), encoding="utf-8")
    temporary.replace(path)


def due(now: datetime, at: time, sent: date | None) -> bool:
    """Whether today's summary should go now: it's past the time, and it hasn't gone today."""
    return now.time() >= at and (sent is None or sent < now.date())


def counted(kinds: Counter[str]) -> str:
    """"3 thoughts · 1 article · 2 voice notes", most first."""
    parts = []
    for kind, count in kinds.most_common():
        one, many = NAMES.get(kind, (kind, kind))
        parts.append(f"{count} {one if count == 1 else many}")
    return " · ".join(parts)


def cut(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def size(lines: list[str]) -> int:
    return sum(len(line) + 1 for line in lines)


def take(lines: list[str], room: int) -> list[str]:
    """As many of `lines` as fit in `room` characters, from the top."""
    kept: list[str] = []
    for line in lines:
        if size(kept) + len(line) + 1 > room:
            break
        kept.append(line)
    return kept


def heading(entries: list[Entry], today: date) -> str:
    first = min(local_day(e) for e in entries)
    when = "Yesterday, " if first == today - timedelta(days=1) else "Since "
    return f"{when}{first:%A} {first.day} {first:%B}"


def text(entries: list[Entry], today: date) -> str:
    """The summary of what came in before `today`, as Telegram HTML, under Telegram's length limit.

    Problems come right after the heading and are kept whole (unless there are more than a message holds); when a
    busy day doesn't fit, it's the lists of titles under each page that are cut short, with how many more there were.
    """
    saved = [e for e in entries if not e.lost]
    out = [f"☀️ <b>{heading(entries, today)}: {len(saved)} saved</b>"]
    if saved:
        out.append(esc(counted(Counter(e.kind for e in saved))))
    places = sorted({e.page for e in saved}, key=lambda page: (page != "", page.lower()))
    blocks = [(["", f"<b>{esc(shown(place)) if place else 'Inbox'}</b> ({sum(e.page == place for e in saved)})"],
               [f"{ICONS.get(e.kind, '•')} {esc(cut(e.title, TITLE_CHARS))}" for e in saved if e.page == place])
              for place in places]
    headers = sum(size(header) + MORE for header, _ in blocks)  # every page is named, whatever else is cut
    problems = [f"{'✗ not saved' if e.lost else '•'} {esc(cut(e.title, 40))}: {esc(cut(e.problem, 120))}"
                for e in entries if e.problem or e.lost]
    if problems:
        out += ["", f"⚠️ <b>{len(problems)} with a problem</b>"]
        kept = take(problems, MESSAGE_CHARS - size(out) - headers - MORE)
        out += kept + ([f"…and {len(problems) - len(kept)} more problems"] if len(kept) < len(problems) else [])
    room = MESSAGE_CHARS - size(out) - headers
    for header, titles in blocks:
        kept = take(titles, room)
        room -= size(kept)
        out += header + kept + ([f"…and {len(titles) - len(kept)} more"] if len(kept) < len(titles) else [])
    final = take(out, MESSAGE_CHARS)  # only a pathological number of pages gets here
    return "\n".join(final)


def unsent(log_file: Path, today: date) -> list[Entry]:
    """Everything logged before today: the log is cut back to today after each summary, so that's what hasn't
    been in one yet, however many days the computer was off."""
    return [e for e in read(log_file) if local_day(e) < today]


# ---------- filing runs ----------

FILED_FILE = "filed.jsonl"


@dataclass(frozen=True)
class Filed:
    """A filing run, for the next morning summary."""
    when: datetime
    notes: int
    filed: int
    kept: int
    problem: str = ""


def record_filed(path: Path, run: Filed) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = {**asdict(run), "when": run.when.isoformat(timespec="seconds"), "problem": run.problem[:200]}
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(fields, ensure_ascii=False) + "\n")


def read_filed(path: Path) -> list[Filed]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    runs: list[Filed] = []
    for line in lines:
        try:
            data = json.loads(line)
            runs.append(Filed(datetime.fromisoformat(data["when"]), int(data["notes"]), int(data["filed"]),
                              int(data["kept"]), str(data.get("problem") or "")))
        except (ValueError, KeyError, TypeError):
            continue
    return runs


def filed_lines(runs: list[Filed], review: str) -> list[str]:
    """What the model filed since the last summary, in a line or two (as Telegram HTML)."""
    done = [run for run in runs if not run.problem]
    out: list[str] = []
    if done:
        filed, kept = sum(r.filed for r in done), sum(r.kept for r in done)
        stayed = f", {kept} kept in the inbox" if kept else ""
        out.append(f"🗂 <b>Filed by the model:</b> {filed} {'note' if filed == 1 else 'notes'}{stayed}. "
                   f"The review list is on {esc(shown(review))}.")
    failed = [run for run in runs if run.problem]
    if failed:
        out.append(f"⚠️ <b>Filing didn't happen</b>{f' ({len(failed)} times)' if len(failed) > 1 else ''}: "
                   f"{esc(cut(failed[-1].problem, 160))}")
    return out
