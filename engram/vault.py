"""Where captures land in the vault.

- A short **capture note** per capture in the inbox folder, with YAML frontmatter (kind, captured, source…).
- The **full source** (an article's text, a video's captions) in the sources folder.
- **Files, images and recordings** in the attachments folder, linked or embedded from the note.
- **A line on one of your pages**, when a prefix sends a capture there: added at the end, nothing else touched.

The house rules: nothing that exists is ever replaced (a taken name becomes "name (2).md"), and a file appears
only when it is complete: it is written under a hidden name first and then linked into place, so a sync service
(iCloud, Dropbox, Syncthing) never sees half a note. Your own pages are only ever appended to, never rewritten, so
an editor that has the page open (Obsidian) simply sees the new line arrive.
"""
from __future__ import annotations

import os
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".tif", ".tiff", ".bmp"})


@dataclass(frozen=True)
class Capture:
    kind: str  # thought, article, link, youtube, x-post, voice, image, file
    title: str
    body: str  # what the note says: the thought, an excerpt, the transcript
    meta: dict[str, str] = field(default_factory=dict)  # source, author, prefix… into the note's frontmatter


def slug(text: str, limit: int) -> str:
    """A filesystem-safe name: "Café — My Plan!" -> "cafe-my-plan"."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    cleaned = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return cleaned[:limit].rstrip("-") or "capture"


def free_name(target: Path) -> Path:
    """`target` if nothing is there yet, else the first free "name (2).ext", "name (3).ext", …"""
    if not target.exists():
        return target
    n = 2
    while (candidate := target.with_name(f"{target.stem} ({n}){target.suffix}")).exists():
        n += 1
    return candidate


def settle(partial: Path, target: Path) -> Path:
    """Move a finished hidden file to the first free name for `target`, never replacing anything.

    A hard link refuses to replace a file, even one that appeared a moment ago. Drives without hard links (exFAT,
    some network shares) instead reserve the name with an exclusive create, then move into it.
    """
    while True:
        final = free_name(target)
        try:
            os.link(partial, final)
        except FileExistsError:
            continue
        except OSError:
            try:
                os.close(os.open(final, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                continue
            try:
                os.replace(partial, final)  # replaces only the empty placeholder reserved just above
            except BaseException:
                final.unlink(missing_ok=True)
                raise
            return final
        partial.unlink()
        return final


def write_new(target: Path, data: bytes) -> Path:
    """Write `data` to `target` (or the first free name like it), complete or not at all."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.stem}.partial{target.suffix}")
    try:
        partial.write_bytes(data)
        return settle(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def create_exactly(target: Path, data: bytes) -> Path:
    """Write `data` to `target` itself, complete or not at all. Unlike `write_new`, a taken name is an error
    (FileExistsError), not a reason to pick another: filing needs the page at the very path it checked."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.stem}.partial{target.suffix}")
    try:
        partial.write_bytes(data)
        try:
            os.link(partial, target)
        except FileExistsError:
            raise
        except OSError:  # a drive without hard links: reserve the name exclusively, then move into it
            os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def gap(tail: bytes, paragraph: bool) -> bytes:
    """What goes between a page's last bytes and a new line: a line break if it lacks one, and for a paragraph
    (a journal entry) a blank line too. Nothing for an empty page."""
    if not tail:
        return b""
    if not paragraph:
        return b"" if tail.endswith(b"\n") else b"\n"
    return b"" if tail.endswith(b"\n\n") else (b"\n" if tail.endswith(b"\n") else b"\n\n")


def append_to(page: Path, text: str, paragraph: bool) -> Path:
    """Add `text` at the end of `page`, never changing what's there. A page that doesn't exist yet appears whole
    (like a note); one that does is opened for appending only, so a file an editor holds open is never replaced."""
    page.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode()
    if not page.exists():
        partial = page.with_name(f".{page.stem}.partial{page.suffix}")
        try:
            partial.write_bytes(data)
            os.link(partial, page)  # refuses if the page appeared meanwhile: then it's appended to below
            return page
        except OSError:  # taken a moment ago, or a drive without hard links: appending is safe either way
            pass
        finally:
            partial.unlink(missing_ok=True)
    with page.open("a+b") as handle:  # every write lands at the end, whatever was read
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - 2))
        handle.write(gap(handle.read(2), paragraph) + data)
    return page


def yaml_value(value: str) -> str:
    """One line, double-quoted, so colons, # and quotes in titles stay text."""
    flat = " ".join(value.split())
    return '"' + flat.replace("\\", "\\\\").replace('"', '\\"') + '"'


def frontmatter(values: dict[str, str]) -> str:
    return "\n".join(["---", *(f"{key}: {yaml_value(value)}" for key, value in values.items() if value), "---"])


def timestamp(when: datetime) -> str:
    """ISO 8601 to the second, with the UTC offset when it's known: 2026-11-30T14:05:12+01:00."""
    return when.isoformat(timespec="seconds")


class Vault:
    def __init__(self, root: Path, inbox: str, sources: str, attachments: str, link_style: str) -> None:
        self.root, self.link_style = root, link_style
        self.inbox, self.sources, self.attachments = root / inbox, root / sources, root / attachments

    def link(self, target: Path, note_folder: Path) -> str:
        """A link from a note to something saved with it: an image is embedded, anything else is linked."""
        embed = "!" if target.suffix.lower() in IMAGE_SUFFIXES else ""
        if self.link_style == "wikilink":
            return f"{embed}[[{target.relative_to(self.root).as_posix()}]]"
        relative = Path(os.path.relpath(target, note_folder)).as_posix()
        return f"{embed}[{target.name}]({urllib.parse.quote(relative)})"

    def save_source(self, capture: Capture, full_text: str, when: datetime) -> Path:
        """The full source text, kept for reading later and for filing."""
        name = f"{when:%Y-%m-%d} {slug(capture.title, 60)}.md"
        header = frontmatter({"title": capture.title, "kind": capture.kind, "captured": timestamp(when),
                              **capture.meta})
        text = f"{header}\n\n# {capture.title}\n\n{full_text.strip()}\n"
        return write_new(self.sources / name, text.encode())

    def save_attachment(self, source: Path, when: datetime) -> Path:
        """A received file, copied in (Telegram files are at most 20 MB)."""
        name = f"{when:%Y-%m-%d} {slug(source.stem, 40)}{source.suffix.lower()}"
        return write_new(self.attachments / name, source.read_bytes())

    def save_note(self, capture: Capture, when: datetime, saved: list[Path]) -> Path:
        """The capture note in the inbox, linking whatever was saved with it."""
        meta = {"kind": capture.kind, "captured": timestamp(when), **capture.meta, "via": "engram"}
        text = f"{frontmatter(meta)}\n\n# {capture.title}\n\n{capture.body.strip()}\n"
        if saved:
            text += "\n**Saved with it:**\n" + "".join(f"- {self.link(p, self.inbox)}\n" for p in saved)
        name = f"{when:%Y-%m-%d %H%M%S} {slug(capture.title, 40)}.md"
        return write_new(self.inbox / name, text.encode())

    def append(self, page: str, text: str, paragraph: bool) -> Path:
        """A line (or a journal entry) added to a page of yours; `page` is inside the vault."""
        return append_to(self.root / page, text, paragraph)

    def pending(self) -> list[str]:
        """Titles of Engram's notes still in the inbox, oldest first."""
        titles: list[str] = []
        if not self.inbox.is_dir():
            return titles
        for note in sorted(self.inbox.glob("*.md")):
            text = note.read_text(encoding="utf-8", errors="replace")
            if 'via: "engram"' not in text.split("\n---", 1)[0]:
                continue
            titles.append(next((line[2:] for line in text.splitlines() if line.startswith("# ")), note.stem))
        return titles
