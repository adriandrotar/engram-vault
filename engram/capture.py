"""Turning what you send into vault captures: thoughts, links (articles, YouTube, X), voice notes, audio files,
images, files.

Each capture is a note in the inbox, plus the full source beside it when there is one. A capture that starts with
one of your prefixes ("todo:") is a line on that prefix's page instead, linking whatever was saved with it. Nothing
you send is ever dropped: a link that can't be read is still saved as a link with your words, a recording that
can't be transcribed is still kept, an image whose text can't be read is still saved and shown, and a line that
can't be added to its page becomes an inbox note.
"""
from __future__ import annotations

import html
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from engram import listen, ocr, rules, sources
from engram.config import Settings, page_file
from engram.rules import Match
from engram.vault import IMAGE_SUFFIXES, Capture, Vault

EXCERPT_WORDS = 80
MAX_LINKS = 5  # links opened from one message; any more are saved as links without being opened
LINE_WORDS = 40  # a recording's words on a task or bullet line; a longer transcript is kept whole as a source
PREFIXES = ("TODO", "IDEA", "JOURNAL")
PREFIX = re.compile(r"^\s*(TODO|IDEA|JOURNAL)\s*:\s*", re.I)
# How Whisper writes a spoken prefix: "To do, pack…", "Todo. Pack…", "Idea: a heatmap…", "Journal - today…"
SPOKEN_PREFIX = re.compile(r"^\s*(to[\s-]?do|idea|journal)\s*[,.:;!-]+\s*", re.I)
RECORDINGS = {"voice": ("🎙", "Voice note"), "audio": ("🎧", "Audio")}  # how a reply and a title name each
log = logging.getLogger("engram")


@dataclass(frozen=True)
class Saved:
    summary: str  # Engram's reply, as Telegram HTML: what it saved
    note: Path  # the inbox note, or the page a prefix sent it to
    kind: str  # thought, article, voice…
    title: str
    page: str  # the page inside the vault a prefix sent it to; "" for the inbox
    problem: str = ""  # what couldn't be done, though the capture was kept: "couldn't read the page (403)"


def esc(text: str) -> str:
    """Text from outside (your words, titles, authors) made safe inside Telegram's HTML."""
    return html.escape(text, quote=False)


def first_words(text: str, count: int) -> str:
    words = text.split()
    return " ".join(words[:count]) + ("…" if len(words) > count else "")


def plain(markdown: str) -> str:
    """Markdown as plain words, for an excerpt: no headings, link targets, emphasis or table bars."""
    lines = [ln for ln in markdown.splitlines() if not ln.lstrip().startswith("#")]
    # [text](url) -> text, also when the url itself has brackets in it (Wikipedia's often do)
    text = re.sub(r"!?\[([^\]]*)\]\((?:[^()\s]|\([^()\s]*\))*\)", r"\1", "\n".join(lines))
    text = re.sub(r"[*_`|>]+", "", text)
    return " ".join(text.split())


def prefix_of(text: str) -> str:
    """"todo", "idea" or "journal" when the text starts with that prefix; "" otherwise."""
    found = PREFIX.match(text)
    return found.group(1).lower() if found else ""


def spoken_prefix(text: str) -> str:
    """A voice note starting with "to do," / "idea." / "journal:" gets the written prefix."""
    found = SPOKEN_PREFIX.match(text)
    if not found:
        return text
    word = re.sub(r"[\s-]", "", found.group(1)).upper()
    rest = text[found.end():]
    return f"{word}: {rest[:1].upper()}{rest[1:]}"


def title_from(text: str, limit: int) -> str:
    """A note title from the first line, without a TODO:/IDEA:/JOURNAL: prefix."""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    line = PREFIX.sub("", line).strip() or "Untitled"
    return line if len(line) <= limit else line[:limit].rsplit(" ", 1)[0] + "…"


def with_comment(comment: str, body: str) -> str:
    """Your words first. A TODO:/IDEA:/JOURNAL: stays at the very start, as typed."""
    if not comment.strip():
        return body
    if PREFIX.match(comment):
        return f"{comment.strip()}\n\n{body}"
    return f"**My note:** {comment.strip()}\n\n{body}"


def minutes(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds >= 60 else f"{seconds} s"


def quoted(text: str) -> str:
    return "\n".join(f"> {line}" for line in text.splitlines())


def shown(page: str) -> str:
    """A page as a reply names it: "Journal/2026-11-30.md" -> "Journal/2026-11-30"."""
    return page[:-3] if page.lower().endswith(".md") else page


def joined(*parts: str) -> str:
    return " — ".join(part.strip() for part in parts if part.strip())


def link_words(filed: Match | None, title: str, url: str) -> str:
    """A link's line on a page: your words, what it is, and where it lives."""
    rest = filed.rest if filed else ""
    return f"{joined(rest, title if title != url else '')} <{url}>"


class Capturer:
    def __init__(self, vault: Vault, settings: Settings) -> None:
        self.vault, self.settings = vault, settings

    @staticmethod
    def meta(comment: str, extra: dict[str, str]) -> dict[str, str]:
        prefix = prefix_of(comment)
        return {**extra, "prefix": prefix} if prefix else extra

    def filed(self, comment: str) -> Match | None:
        """The prefix rule your words start with, if any."""
        return rules.written(comment, self.settings.rules)

    def keep(self, capture: Capture, when: datetime, saved: list[Path], filed: Match | None, words: str,
             summary: str, problem: str = "") -> Saved:
        """Save a capture where it belongs: a line on its prefix's page, or else a note in the inbox. If the page
        can't be written (it's a folder, or not writable), the capture becomes an inbox note and the reply says so."""
        if filed is None:
            note = self.vault.save_note(capture, when, saved)
            return Saved(summary, note, capture.kind, capture.title, "", problem)
        page = page_file(filed.rule.page, when.date())
        links = [self.vault.link(path, (self.vault.root / page).parent) for path in saved]
        try:
            written = self.vault.append(page, rules.line(filed.rule, words, links, when), filed.rule.style == "entry")
        except (OSError, ValueError) as error:  # ValueError: a path the system refuses outright
            log.exception("couldn't add a capture to %s", page)
            reason = error.strerror if isinstance(error, OSError) and error.strerror else type(error).__name__
            why = f"couldn't add it to {page} ({reason})"
            note = self.vault.save_note(capture, when, saved)
            reply = f"✗ I {esc(why)}, so it's in the inbox instead."
            return Saved("\n".join(filter(None, [summary, reply])), note, capture.kind, capture.title, "",
                         joined(problem, why))
        where = f"✓ {esc(rules.label(filed.rule))} → {esc(shown(page))}"
        reply = f"{summary}\n{where}" if summary else f"{where}: “{esc(first_words(words, 12))}”"
        return Saved(reply, written, capture.kind, capture.title, page, problem)

    def text(self, text: str, when: datetime, hidden: Sequence[str] = ()) -> list[Saved]:
        """A typed message: each link becomes its own capture (with your words as the note); no links = a thought.

        Links in `hidden` (addresses behind words, as in a forwarded post) are saved but never opened: where they go
        wasn't shown. Only the first MAX_LINKS links are opened; any more are saved as links too."""
        found = sources.clean_urls_in(text)
        if not found:
            filed = self.filed(text)
            if filed is not None and filed.rest:
                return [self.keep(Capture("thought", title_from(filed.rest, 70), text), when, [], filed, filed.rest,
                                  "")]
            title = title_from(text, 70)
            note = self.vault.save_note(Capture("thought", title, text, self.meta(text, {})), when, [])
            return [Saved(f"💭 Thought saved: “{esc(first_words(text, 12))}”", note, "thought", title, "")]
        comment = text
        for written, _ in sorted(found, key=lambda pair: len(pair[0]), reverse=True):  # longest first: a/b vs a/b/c
            comment = comment.replace(written, "")
        comment = " ".join(comment.split())
        unique = list(dict.fromkeys(cleaned for _, cleaned in found))
        unseen = {cleaned for _, cleaned in sources.clean_urls_in("\n".join(hidden))}
        opened = [url for url in unique if url not in unseen][:MAX_LINKS]
        return [self.link(url, comment, when) if url in opened else
                self.saved_link(url, comment, "it was hidden behind words in the message, so Engram didn't open it"
                                if url in unseen else f"only the first {MAX_LINKS} links of a message are opened",
                                when)
                for url in unique]

    def link(self, url: str, comment: str, when: datetime) -> Saved:
        try:
            match sources.kind_of(url):
                case "youtube":
                    return self.video(url, comment, when)
                case "x-post":
                    return self.post(url, comment, when)
                case _:
                    return self.article(url, comment, when)
        except sources.SourceError as error:
            return self.bare_link(url, comment, str(error), when)
        except Exception:  # whatever happens while reading, the link itself is never lost; the cause is logged
            log.exception("reading a link failed unexpectedly")
            return self.bare_link(url, comment, "something unexpected went wrong (it's in Engram's log)", when)

    def bare_link(self, url: str, comment: str, why: str, when: datetime) -> Saved:
        return self.plain_link(url, comment, f"Engram couldn't read it: {why}", when,
                               f"🔗 Link saved, but I couldn't read the page: {esc(why)}.",
                               f"couldn't read the page: {why}")

    def saved_link(self, url: str, comment: str, why: str, when: datetime) -> Saved:
        """A link saved as it is, without opening it."""
        return self.plain_link(url, comment, f"Engram saved it without opening it: {why}", when,
                               f"🔗 Link saved without opening it: {esc(why)}.")

    def plain_link(self, url: str, comment: str, remark: str, when: datetime, reply: str, problem: str = "") -> Saved:
        body = with_comment(comment, f"<{url}>\n\n_({remark}.)_")
        title = title_from(comment, 70) if comment.strip() else url
        filed = self.filed(comment)
        return self.keep(Capture("link", title, body, self.meta(comment, {"source": url})), when, [], filed,
                         link_words(filed, "", url), reply, problem)

    def article(self, url: str, comment: str, when: datetime) -> Saved:
        article = sources.read_article(url)
        details = {"source": url, **{k: v for k, v in (("author", article.author), ("site", article.site),
                                                        ("published", article.date)) if v}}
        full = self.vault.save_source(Capture("article", article.title, "", details), article.text, when)
        body = with_comment(comment, f"<{url}>\n\n> {first_words(plain(article.text), EXCERPT_WORDS)}")
        filed = self.filed(comment)
        return self.keep(Capture("article", article.title, body, self.meta(comment, details)), when, [full], filed,
                         link_words(filed, article.title, url),
                         f"📰 Article saved: <b>{esc(article.title)}</b> · {len(article.text.split()):,} words")

    def video(self, url: str, comment: str, when: datetime) -> Saved:
        video = sources.read_video(url, self.settings.caption_languages)
        details = {"source": url, "channel": video.channel, "length": minutes(video.duration_s)}
        saved: list[Path] = []
        if video.captions:
            details["captions"] = video.captions_language
            saved.append(self.vault.save_source(Capture("youtube", video.title, "", details), video.captions, when))
            about, heard = f"> {first_words(video.captions, EXCERPT_WORDS)}", "captions saved"
        else:
            about, heard = "_(The video has no captions Engram could fetch.)_", "no captions"
        body = with_comment(comment, f"<{url}>\n\n{video.channel} · {minutes(video.duration_s)}\n\n{about}")
        filed = self.filed(comment)
        return self.keep(Capture("youtube", video.title, body, self.meta(comment, details)), when, saved, filed,
                         link_words(filed, video.title, url),
                         f"▶️ Video saved: <b>{esc(video.title)}</b> · {minutes(video.duration_s)} · {heard}")

    def post(self, url: str, comment: str, when: datetime) -> Saved:
        post = sources.read_post(url)
        body = with_comment(comment, f"<{url}>\n\n{quoted(post.text)}\n> — {post.author}")
        details = {"source": url, "author": post.author}
        title = f"{post.author}: {title_from(post.text, 50)}"
        filed = self.filed(comment)
        return self.keep(Capture("x-post", title, body, self.meta(comment, details)), when, [], filed,
                         link_words(filed, title, url),
                         f"𝕏 Post saved: {esc(post.author)}: “{esc(first_words(post.text, 12))}”")

    def voice(self, audio: Path, comment: str, when: datetime, kind: str = "voice") -> Saved:
        """A voice note, or an audio file (`kind` "audio"): the recording is kept first, then transcribed on this
        computer. If it can't be transcribed, the recording is still saved, with a line saying why.

        A prefix in the caption, or spoken at the start ("To do, call the bank."), sends it to that prefix's page."""
        icon, untitled = RECORDINGS[kind]
        if kind == "audio":
            untitled = audio.name
        kept = self.vault.save_attachment(audio, when)
        filed = self.filed(comment)
        try:
            heard = listen.transcribe(audio, self.settings.voice_language)
        except listen.ListenError as error:
            body = with_comment(comment, f"_(Engram couldn't transcribe it: {error}.)_")
            title = title_from(comment, 70) if comment.strip() else untitled
            return self.keep(Capture(kind, title, body, self.meta(comment, {})), when, [kept], filed,
                             joined(filed.rest if filed else "", f"_(not transcribed: {error})_"),
                             f"{icon} Recording saved, but I couldn't transcribe it: {esc(str(error))}.",
                             f"couldn't transcribe it: {error}")
        details = {"language": heard.language} if heard.language else {}
        said = None if filed else rules.spoken(heard.text, self.settings.rules)
        rule = filed or (said if said is not None and said.rest else None)
        if rule is not None:  # the caption's prefix first (the transcript is the words), else a spoken one
            words = joined(rule.rest, heard.text) if filed else joined(rule.rest, comment)
            capture, keeping, short = Capture(kind, title_from(words, 70), words, details), [kept], words
            if rule.rule.style != "entry" and len(words.split()) > LINE_WORDS:  # a journal entry holds it all
                keeping.append(self.vault.save_source(capture, words, when))
                short = first_words(words, LINE_WORDS)
            return self.keep(capture, when, keeping, rule, short,
                             f"{icon} Transcribed: “{esc(first_words(words, 40))}”")
        text = spoken_prefix(heard.text)
        prefixed = comment if prefix_of(comment) else text
        note = self.vault.save_note(Capture(kind, title_from(text, 70), with_comment(comment, text),
                                            self.meta(prefixed, details)), when, [kept])
        saved = "Voice note saved" if kind == "voice" else "Audio transcribed"
        return Saved(f"{icon} {saved}: “{esc(first_words(text, 40))}”", note, kind, title_from(text, 70), "")

    def file(self, path: Path, caption: str, when: datetime) -> Saved:
        """A file or image kept in the vault. An image also gets its text read, so a screenshot is searchable."""
        kept = self.vault.save_attachment(path, when)
        filed = self.filed(caption)
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            title = title_from(caption, 70) if caption.strip() else path.name
            return self.keep(Capture("file", title, caption.strip() or f"_{path.name}_", self.meta(caption, {})),
                             when, [kept], filed, (filed.rest if filed else "") or path.name,
                             f"📎 File saved: <b>{esc(path.name)}</b>")
        try:
            seen, problem = ocr.read_text(path, self.settings.ocr_languages), ""
        except ocr.OcrError as error:
            seen, problem = "", str(error)
        parts = [caption.strip()] if caption.strip() else []
        if seen:
            parts.append(f"**Text in the image:**\n\n{quoted(seen)}")
        elif problem:
            parts.append(f"_(Engram couldn't read text in it: {problem}.)_")
        title = title_from(caption, 70) if caption.strip() else (title_from(seen, 70) if seen else "Image")
        read = f" · read {len(seen.split())} words in it" if seen else ""
        words = (filed.rest if filed else "") or (title_from(seen, 70) if seen else "")
        return self.keep(Capture("image", title, "\n\n".join(parts), self.meta(caption, {})), when, [kept], filed,
                         words, f"🖼 Image saved{read}", f"couldn't read text in it: {problem}" if problem else "")
