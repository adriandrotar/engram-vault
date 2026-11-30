"""Engram, the Telegram side: it listens for its owner's messages and saves each one into the vault.

Messages are fetched by long polling (`getUpdates`), so Engram needs no open port, domain or certificate: it only
ever calls out to Telegram. Each message is handled in turn: a quick "⏳" reply, the capture, then the reply is
edited to say what was saved. Telegram keeps a message until Engram has handled it, and Engram remembers the last
one it finished, so a restart neither loses nor repeats a capture. Between polls, once a day, it files the inbox
with the model you chose (if any; `/file` does it on demand), and sends the morning summary of what was captured
since the last one.

Only the owner is answered. Anyone else who finds the bot is ignored without a word, and so is anything sent in a
group or channel.
"""
from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from engram import filing, summary
from engram.capture import Capturer, Saved, esc, first_words
from engram.config import Rule, clock_time
from engram.filing import Outcome
from engram.summary import Entry
from engram.telegram import MAX_DOWNLOAD, Bot, Json, TelegramError, explain, field, updates_of

log = logging.getLogger("engram")

POLL_S = 50
OFFSET_FILE = "offset"

HELP = (
    "<b>Engram</b> saves what you send me into your notes.\n\n"
    "• A message is saved as a thought.\n"
    "• A link (an article, a YouTube video, an X post) is saved with its text. Words next to it become your note.\n"
    "• A voice note or an audio file is transcribed on your computer, and the recording is kept.\n"
    "• A screenshot or photo is saved, with the text read out of it. Any other file is saved and linked.\n\n"
)
MARKED = "Start with <code>TODO:</code>, <code>IDEA:</code> or <code>JOURNAL:</code> to mark what it is.\n"
INBOX_HELP = "/inbox lists what's waiting in your inbox."
FILE_HELP = "\n/file files the inbox now, with your model."
INBOX_SHOWN, TITLE_CHARS, MESSAGE_CHARS = 30, 80, 3800  # Telegram's limit is 4096 characters a message
# Audio sent as a file rather than recorded in Telegram: by its type, or by its name when the type is vague.
AUDIO_SUFFIXES = frozenset({".m4a", ".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".aac", ".aif", ".aiff",
                            ".amr", ".wma", ".caf", ".weba"})
AUDIO_TYPES = {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
               "audio/m4a": ".m4a", "audio/aac": ".aac", "audio/ogg": ".ogg", "audio/opus": ".opus",
               "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/flac": ".flac", "audio/x-flac": ".flac"}
TOO_BIG = "Telegram only lets bots receive files up to 20 MB, so I couldn't save it"


def help_text(rules: tuple[Rule, ...], filing_on: bool = False) -> str:
    """/help: what Engram does, the prefixes this vault uses (or, with none, the phase-one markers), and /file when
    a model files the inbox."""
    more = FILE_HELP if filing_on else ""
    if not rules:
        return HELP + MARKED + INBOX_HELP + more
    words = [f"<code>{esc(rule.prefix)}:</code>" for rule in rules]
    listed = words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]
    return HELP + f"Start with {listed} to send it straight to its page.\n" + INBOX_HELP + more


def filed_text(outcome: Outcome) -> str:
    """The answer to /file: what the run did, in a line or two (after what was found from an earlier run, if
    anything)."""
    before = f"⚠ {esc(outcome.recovered[:600])}.\n\n" if outcome.recovered else ""
    if outcome.notes == 0:
        return before + "🗂 Nothing to file: the inbox is empty."
    if outcome.problem:
        stay = "it stays" if outcome.notes == 1 else f"all {outcome.notes} stay"
        return before + f"✗ Nothing was filed, and {stay} in the inbox: {esc(outcome.problem[:300])}"
    kept = f"; {outcome.kept} kept in the inbox" if outcome.kept else ""
    return before + (f"🗂 Filed {outcome.filed} of {outcome.notes}{kept}. The review list is on "
                     f"{esc(filing.REVIEW_PAGE[:-3])}; <code>engram undo</code> puts this run back.")


def from_owner(update: Json, owner: int) -> Json | None:
    """The update's message when the owner sent it in a private chat with the bot; None for anything else
    (someone else, a group, a channel, an edit, a button)."""
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    sender, chat = message.get("from"), message.get("chat")
    if not isinstance(sender, dict) or sender.get("id") != owner or sender.get("is_bot"):
        return None
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    return message


def safe_name(name: str) -> str:
    """A received file's name, safe to use as a path: no folders, no leading dots, not too long."""
    base = Path(name.replace("\\", "/")).name.lstrip(".")
    base = "".join(c for c in base if c.isprintable())
    stem, suffix = Path(base).stem[:80], Path(base).suffix[:10]
    return f"{stem or 'file'}{suffix}"


def incoming_file(message: Json) -> tuple[str, str, int] | None:
    """(file id, name, size) for a file sent: a document, a photo (the largest size), an audio file or a video."""
    if isinstance(document := message.get("document"), dict):
        return str(document["file_id"]), str(document.get("file_name") or "file"), int(document.get("file_size") or 0)
    for kind, suffix in (("audio", ".m4a"), ("video", ".mp4"), ("animation", ".mp4")):
        if isinstance(found := message.get(kind), dict):
            name = str(found.get("file_name") or f"{kind}{suffix}")
            return str(found["file_id"]), name, int(found.get("file_size") or 0)
    if isinstance(photos := message.get("photo"), list) and photos:
        best = photos[-1]  # Telegram lists sizes small to large
        return str(best["file_id"]), "photo.jpg", int(best.get("file_size") or 0)
    return None


def incoming_audio(message: Json) -> tuple[str, str, int] | None:
    """(file id, name, size) for audio sent as a file: an audio message (music, a memo shared from another app), or
    a document that is audio by its type or its name."""
    found = message.get("audio")
    if not isinstance(found, dict):
        document = message.get("document")
        if not isinstance(document, dict):
            return None
        kind = str(document.get("mime_type") or "").lower()
        if not kind.startswith("audio/") and Path(str(document.get("file_name") or "")).suffix.lower() \
                not in AUDIO_SUFFIXES:
            return None
        found = document
    kind = str(found.get("mime_type") or "").lower()
    name = str(found.get("file_name") or f"audio{AUDIO_TYPES.get(kind, '.m4a')}")
    return str(found["file_id"]), name, int(found.get("file_size") or 0)


def incoming_voice(message: Json) -> tuple[str, str, int] | None:
    """(file id, name, size) for a recorded voice note or a round video note."""
    for kind, name in (("voice", "voice.oga"), ("video_note", "video-note.mp4")):
        if isinstance(found := message.get(kind), dict):
            return str(found["file_id"]), name, int(found.get("file_size") or 0)
    return None


def hidden_links(message: Json) -> list[str]:
    """The addresses behind words that were made into links (Telegram hides those), unless the text shows them."""
    text = str(message.get("text") or "")
    hidden = [str(e["url"]) for e in message.get("entities") or []
              if isinstance(e, dict) and e.get("type") == "text_link" and isinstance(e.get("url"), str)]
    return [url for url in dict.fromkeys(hidden) if url not in text]


def text_with_links(message: Json) -> str:
    """The message's text, plus the addresses behind words that were made into links. Those are saved as links,
    never opened: where they go wasn't shown."""
    text = str(message.get("text") or "")
    extra = hidden_links(message)
    return "\n".join([text, *extra]) if extra else text


def sent_at(message: Json) -> datetime:
    """When the message was sent, in this computer's time zone (not when Engram got round to it)."""
    stamp = message.get("date")
    moment = datetime.fromtimestamp(stamp) if isinstance(stamp, int) else datetime.now()
    return moment.astimezone()


def refused_for_good(error: TelegramError) -> bool:
    """A 4xx other than 429 (too many requests): sending the same thing again won't help."""
    return 400 <= error.code < 500 and error.code != 429


def explain_briefly(error: Exception) -> str:
    """A failure in a few words for the morning summary; the full story is in Engram's log."""
    words = str(error).strip()
    return f"{type(error).__name__}: {words}"[:160] if words else type(error).__name__


def megabytes(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"


def inbox_text(titles: list[str]) -> str:
    if not titles:
        return "🧠 Nothing waiting: the inbox is empty."
    head = f"🧠 <b>{len(titles)} waiting in the inbox:</b>"
    lines: list[str] = []
    for title in titles[:INBOX_SHOWN]:
        short = title if len(title) <= TITLE_CHARS else title[:TITLE_CHARS - 1] + "…"
        line = f"• {esc(short)}"
        if len(head) + sum(len(x) + 1 for x in lines) + len(line) > MESSAGE_CHARS:
            break
        lines.append(line)
    more = f"\n…and {len(titles) - len(lines)} more" if len(titles) > len(lines) else ""
    return "\n".join([head, *lines]) + more


def summaries(lines: list[str]) -> str:
    """One reply for several captures (a message with many links), kept under Telegram's length limit."""
    shown: list[str] = []
    for line in lines:
        if sum(len(x) + 1 for x in shown) + len(line) > MESSAGE_CHARS:
            break
        shown.append(line)
    more = f"\n…and {len(lines) - len(shown)} more saved" if len(lines) > len(shown) else ""
    return "\n".join(shown) + more


class Engram:
    def __init__(self, bot: Bot, owner: int, capturer: Capturer, work_dir: Path,
                 file_now: Callable[[datetime], Outcome] | None = None) -> None:
        self.bot, self.owner, self.capturer, self.work_dir = bot, owner, capturer, work_dir
        self.log_file = work_dir.parent / summary.LOG_FILE  # what was captured, for the morning summary
        self.sent_file = work_dir.parent / summary.SENT_FILE  # the day it last went, across restarts
        self.sent_on: date | None = None  # and in memory, in case that file can't be written
        self.file_now = file_now  # files the inbox with the model; None when there's no model
        state = work_dir.parent / filing.STATE_FOLDER
        self.filed_file = state / summary.FILED_FILE  # filing runs since the last summary
        self.ran_file = state / filing.RAN_FILE  # the day the nightly filing last ran
        self.ran_on: date | None = None

    # ---------- talking ----------

    def say(self, text: str, reply_to: int | None) -> int:
        body: Json = {"chat_id": self.owner, "text": text, "parse_mode": "HTML",
                      "link_preview_options": {"is_disabled": True}}
        if reply_to is not None:
            body["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return field(self.bot.call("sendMessage", body, timeout=30), "message_id", int)

    def edit(self, message_id: int, text: str) -> None:
        body: Json = {"chat_id": self.owner, "message_id": message_id, "text": text, "parse_mode": "HTML",
                      "link_preview_options": {"is_disabled": True}}
        try:
            self.bot.call("editMessageText", body, timeout=30)
        except TelegramError as error:
            if "message is not modified" not in str(error):
                raise

    def say_safely(self, text: str) -> None:
        try:
            self.say(text, None)
        except TelegramError:
            log.exception("couldn't send a message")

    # ---------- incoming ----------

    def handle(self, update: Json) -> None:
        message = from_owner(update, self.owner)
        if message is None:
            log.info("ignored an update that wasn't a private message from the owner")
            return
        reply_to = message.get("message_id") if isinstance(message.get("message_id"), int) else None
        text = text_with_links(message).strip()
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if command in ("/start", "/help"):
            self.say(help_text(self.capturer.settings.rules, self.file_now is not None), reply_to)
        elif command == "/inbox":
            self.say(inbox_text(self.capturer.vault.pending()), reply_to)
        elif command == "/file":
            if self.file_now is None:
                self.say("No model files the inbox yet: run <code>engram setup</code> on your computer and choose "
                         "one.", reply_to)
                return
            progress = self.say("🗂 Filing the inbox…", reply_to)
            self.edit(progress, filed_text(self.file_now(datetime.now().astimezone())))
        elif (voice := incoming_voice(message)) is not None:
            self.receive(message, *voice, reply_to, how="voice")
        elif (audio := incoming_audio(message)) is not None:
            self.receive(message, *audio, reply_to, how="audio")
        elif (found := incoming_file(message)) is not None:
            self.receive(message, *found, reply_to, how="file")
        elif text and not command:
            progress = self.say("⏳ Saving…", reply_to)
            when = sent_at(message)
            self.saving(progress, Entry(when, "message", first_words(text, 8), "", lost=True),
                        lambda: self.capturer.text(text, when, hidden_links(message)))
        elif command:
            self.say("I don't know that command. /help shows what I can do.", reply_to)
        else:
            self.say("I can't save that kind of message yet: text, links, voice notes, images and files work.",
                     reply_to)

    def receive(self, message: Json, file_id: str, name: str, size: int, reply_to: int | None, how: str) -> None:
        """A voice note, an audio file (both transcribed) or any other file, downloaded and then captured."""
        caption, when = str(message.get("caption") or ""), sent_at(message)
        what = "voice note" if how == "voice" else safe_name(name)
        if size > MAX_DOWNLOAD:
            advice = " Split the recording, or send it in a smaller format (m4a, opus)." if how != "file" else ""
            self.say(f"That's {megabytes(size)}; {TOO_BIG}.{advice}", reply_to)
            self.note(Entry(when, how, what, "", f"{megabytes(size)}, over Telegram's 20 MB for bots", lost=True))
            return
        progress = self.say("🎙 Transcribing…" if how != "file" else "⏳ Saving…", reply_to)
        folder = self.work_dir / f"{message.get('message_id', 0)}-{time.time_ns()}"

        def save() -> list[Saved]:
            received = self.bot.download(file_id, folder / safe_name(name))
            if how == "file":
                return [self.capturer.file(received, caption, when)]
            return [self.capturer.voice(received, caption, when, kind=how)]

        try:
            self.saving(progress, Entry(when, how, what, "", lost=True), save)
        finally:  # the vault has its own copy now; this one was only Engram's working copy
            shutil.rmtree(folder, ignore_errors=True)

    def saving(self, progress: int, failed: Entry, save: Callable[[], list[Saved]]) -> None:
        """Run one capture and edit its "⏳" reply into what was saved, or into a short failure note. Either way it
        goes into the log the morning summary is made from (`failed` says what it was, should it fail)."""
        try:
            saved = save()
        except Exception as error:  # one capture failing must never stop Engram; the cause goes to the log
            log.exception("couldn't save a capture")
            self.note(replace(failed, problem=explain_briefly(error)))
            self.safe_edit(progress, "✗ I couldn't save that one; the reason is in Engram's log.")
            return
        for one in saved:
            self.note(Entry(failed.when, one.kind, one.title, one.page, one.problem))
        self.edit(progress, summaries([one.summary for one in saved]))

    def note(self, entry: Entry) -> None:
        """Log a capture for the morning summary (nothing is kept when it's off). Losing a line of the log must
        never lose the capture."""
        if clock_time(self.capturer.settings.morning_summary) is None:
            return
        try:
            summary.record(self.log_file, entry)
        except OSError:
            log.exception("couldn't note a capture for the morning summary")

    # ---------- the morning summary ----------

    def morning(self, now: datetime) -> None:
        """Send the summary of what came in before today, if it's time and it hasn't gone today. Nothing captured
        sends nothing. If Telegram can't be reached, it's tried again on the next round; if Telegram refuses it
        outright, today's is given up (logged once) rather than tried all day."""
        at = clock_time(self.capturer.settings.morning_summary)
        sent = [day for day in (summary.last_sent(self.sent_file), self.sent_on) if day is not None]
        if at is None or not summary.due(now, at, max(sent, default=None)):
            return
        entries = summary.unsent(self.log_file, now.date())
        runs = summary.read_filed(self.filed_file)
        if entries or runs:
            parts = [summary.text(entries, now.date())] if entries else []
            parts.append("\n".join(summary.filed_lines(runs, filing.REVIEW_PAGE)))
            try:
                self.say("\n\n".join(part for part in parts if part), None)
            except TelegramError as error:
                if not refused_for_good(error):
                    raise  # a network failure, a 5xx or 429: tried again next round
                log.error("Telegram refused the morning summary (%s); it isn't tried again today", error)
        self.sent_on = now.date()
        summary.mark_sent(self.sent_file, now.date())
        summary.keep_from(self.log_file, now.date())
        self.filed_file.unlink(missing_ok=True)

    # ---------- the nightly filing ----------

    def nightly(self, now: datetime) -> None:
        """File the inbox once a day at the time in `filing`; a computer that was off then files it as soon as
        Engram runs again that day. It's marked as done before it starts, so it never runs twice in a day, even
        if it fails (the failure is on the review list and in the morning summary)."""
        at = clock_time(self.capturer.settings.filing, "filing")
        ran = [day for day in (summary.last_sent(self.ran_file), self.ran_on) if day is not None]
        if at is None or self.file_now is None or not summary.due(now, at, max(ran, default=None)):
            return
        self.ran_on = now.date()
        summary.mark_sent(self.ran_file, now.date())
        outcome = self.file_now(now)
        log.info("nightly filing: %d notes, %d filed, %d kept%s", outcome.notes, outcome.filed, outcome.kept,
                 f"; {outcome.problem}" if outcome.problem else "")

    def safe_edit(self, message_id: int, text: str) -> None:
        try:
            self.edit(message_id, text)
        except TelegramError:
            log.exception("couldn't update message %s", message_id)

    # ---------- the loop ----------

    def read_offset(self) -> int:
        try:
            return int((self.work_dir.parent / OFFSET_FILE).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0

    def write_offset(self, offset: int) -> None:
        path = self.work_dir.parent / OFFSET_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{OFFSET_FILE}.tmp")
        temporary.write_text(str(offset), encoding="utf-8")
        temporary.replace(path)

    def poll_once(self, offset: int) -> int:
        """Fetch and handle what's waiting; the next offset. One bad message never stops the rest."""
        updates = updates_of(self.bot.call("getUpdates", {"offset": offset, "timeout": POLL_S,
                                                          "allowed_updates": ["message"]}, timeout=POLL_S + 15))
        for update in updates:
            try:
                self.handle(update)
            except Exception:  # a bad message must not take Engram down; it's logged with its traceback
                log.exception("couldn't handle a message")
                self.say_safely("✗ I couldn't handle that one; the reason is in Engram's log.")
            offset = int(update["update_id"]) + 1  # checked to be an int by updates_of
            self.write_offset(offset)
        return offset

    def run_forever(self) -> None:
        offset, failures = self.read_offset(), 0
        log.info("Engram is listening")
        while True:
            try:
                offset = self.poll_once(offset)
                failures = 0
            except TelegramError as error:
                failures += 1
                log.warning("polling failed (%d in a row): %s", failures, explain(error))
                time.sleep(min(60, 2 ** failures))
            try:  # after polling, so what Telegram kept while Engram was off is filed and in the summary
                self.nightly(datetime.now().astimezone())
            except Exception:  # filing must never stop capturing; the cause goes to the log
                log.exception("the nightly filing failed")
            try:
                self.morning(datetime.now().astimezone())
            except (TelegramError, OSError) as error:
                log.warning("couldn't send the morning summary: %s", error)
