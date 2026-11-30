from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from engram import capture, listen, ocr, sources, summary
from engram.bot import (
    Engram,
    from_owner,
    help_text,
    inbox_text,
    incoming_audio,
    incoming_file,
    safe_name,
    sent_at,
    summaries,
    text_with_links,
)
from engram.capture import Capturer
from engram.config import STARTER_RULES, Settings
from engram.filing import Outcome
from engram.listen import Heard
from engram.sources import SourceError
from engram.summary import Entry
from engram.telegram import Json, TelegramError
from engram.vault import Vault
from tests.fakes import OWNER, FakeBot, message, settings, update

STRANGER = 999


def engram(tmp_path: Path, files: dict[str, bytes], updates: list[list[Json]],
           configured: Settings | None = None) -> tuple[Engram, FakeBot]:
    fake = FakeBot(files, updates)
    vault = Vault(tmp_path / "vault", "inbox", "engram/sources", "engram/attachments", "wikilink")
    capturer = Capturer(vault, configured or replace(settings(tmp_path / "vault"), morning_summary="08:00"))
    return Engram(fake, OWNER, capturer, tmp_path / "cache" / "incoming"), fake


def inbox(tmp_path: Path) -> list[str]:
    return [p.read_text() for p in sorted((tmp_path / "vault" / "inbox").glob("*.md"))]


def test_only_the_owners_private_messages_count() -> None:
    assert from_owner(update(1, {"text": "hi"}), OWNER) is not None
    assert from_owner(update(1, {"text": "hi"}, sender=STRANGER), OWNER) is None
    assert from_owner(update(1, {"text": "hi"}, chat_type="group"), OWNER) is None
    assert from_owner({"update_id": 1, "edited_message": message({"text": "hi"})}, OWNER) is None
    assert from_owner({"update_id": 1, "channel_post": {"text": "hi"}}, OWNER) is None


def test_strangers_are_ignored_without_a_word(tmp_path: Path) -> None:
    e, fake = engram(tmp_path, {}, [])
    e.handle(update(1, {"text": "let me in"}, sender=STRANGER))
    e.handle(update(2, {"text": "/start"}, sender=STRANGER))
    assert fake.calls == [] and inbox(tmp_path) == []


def test_a_thought_is_saved_and_the_reply_says_so(tmp_path: Path) -> None:
    e, fake = engram(tmp_path, {}, [])
    e.handle(update(1, {"text": "TODO: renew the passport"}))
    [note] = inbox(tmp_path)
    assert 'prefix: "todo"' in note and "# renew the passport" in note
    assert fake.methods() == ["sendMessage", "editMessageText"] and "Thought saved" in fake.texts()[-1]
    assert fake.calls[0][1]["chat_id"] == OWNER and fake.calls[0][1]["reply_parameters"]["message_id"] == 1


def test_a_voice_note_is_transcribed_into_the_inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("Bonjour, ceci est une note", "fr"))
    e, fake = engram(tmp_path, {"v1": b"opus"}, [])
    e.handle(update(1, {"voice": {"file_id": "v1", "file_size": 4, "duration": 3}}))
    [note] = inbox(tmp_path)
    assert 'kind: "voice"' in note and "Bonjour, ceci est une note" in note and 'language: "fr"' in note
    assert fake.texts()[0] == "🎙 Transcribing…" and "Voice note saved" in fake.texts()[-1]
    assert (tmp_path / "vault" / "engram" / "attachments").is_dir()
    assert not list((tmp_path / "cache" / "incoming").iterdir())  # the working copy is gone


def test_a_photo_and_a_document_are_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr, "read_text", lambda _p, _l: "Gate B12")
    e, fake = engram(tmp_path, {"small": b"s", "big": b"jpeg", "d1": b"%PDF"}, [])
    e.handle(update(1, {"photo": [{"file_id": "small", "file_size": 1}, {"file_id": "big", "file_size": 4}],
                        "caption": "boarding pass"}))
    e.handle(update(2, {"document": {"file_id": "d1", "file_name": "../../lease.pdf", "file_size": 4}}))
    photo, pdf = inbox(tmp_path)
    assert 'kind: "image"' in photo and "boarding pass" in photo and "> Gate B12" in photo
    assert 'kind: "file"' in pdf and "lease.pdf]]" in pdf
    [kept] = (tmp_path / "vault" / "engram" / "attachments").glob("* photo.jpg")
    assert kept.read_bytes() == b"jpeg"


def test_files_over_twenty_megabytes_are_refused_politely(tmp_path: Path) -> None:
    e, fake = engram(tmp_path, {}, [])
    e.handle(update(1, {"document": {"file_id": "huge", "file_name": "film.mov", "file_size": 25 * 1024 * 1024}}))
    assert "20 MB" in fake.texts()[-1] and inbox(tmp_path) == []


def test_commands_and_unsupported_messages_get_a_short_answer(tmp_path: Path) -> None:
    e, fake = engram(tmp_path, {}, [])
    e.handle(update(1, {"text": "/start"}))
    assert "Engram" in fake.texts()[-1]
    e.handle(update(2, {"text": "/frobnicate"}))
    assert "/help" in fake.texts()[-1]
    e.handle(update(3, {"sticker": {"file_id": "s"}}))
    assert "can't save that kind" in fake.texts()[-1] and inbox(tmp_path) == []
    e.handle(update(4, {"text": "a thought"}))
    e.handle(update(5, {"text": "/inbox@my_engram_bot"}))
    assert "1 waiting" in fake.texts()[-1] and "a thought" in fake.texts()[-1]


def test_a_capture_that_fails_says_so_and_the_next_one_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    e, fake = engram(tmp_path, {}, [])
    original = Capturer.text

    def broken(self: Capturer, text: str, when: object, hidden: object) -> object:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(Capturer, "text", broken)
    e.handle(update(1, {"text": "first"}))
    assert "couldn't save that one" in fake.texts()[-1]
    monkeypatch.setattr(Capturer, "text", original)
    e.handle(update(2, {"text": "second"}))
    assert "Thought saved" in fake.texts()[-1] and len(inbox(tmp_path)) == 1


def test_polling_handles_everything_and_survives_a_bad_message(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(_url: str) -> None:
        raise SourceError("offline")

    monkeypatch.setattr(sources, "read_article", offline)
    batch = [update(10, {"text": "one"}), {"update_id": 11, "message": {"from": {"id": OWNER}, "chat": "garbled"}},
             update(12, {"text": "https://a.example/x"})]
    e, fake = engram(tmp_path, {}, [batch])
    assert e.poll_once(0) == 13
    assert len(inbox(tmp_path)) == 2 and fake.calls[0][1]["offset"] == 0


def test_a_message_that_crashes_is_reported_and_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    e, fake = engram(tmp_path, {}, [[update(5, {"text": "/inbox"}), update(6, {"text": "fine"})]])

    def broken() -> list[str]:
        raise UnicodeDecodeError("utf-8", b"", 0, 1, "bad")

    monkeypatch.setattr(e.capturer.vault, "pending", broken)
    assert e.poll_once(0) == 7
    assert any("couldn't handle that one" in t for t in fake.texts()) and len(inbox(tmp_path)) == 1


def test_the_place_in_the_queue_survives_a_restart(tmp_path: Path) -> None:
    e, _ = engram(tmp_path, {}, [[update(41, {"text": "kept once"})]])
    assert e.read_offset() == 0
    e.poll_once(e.read_offset())
    again, fake = engram(tmp_path, {}, [])
    assert again.read_offset() == 42
    again.poll_once(again.read_offset())
    assert fake.calls[0][1]["offset"] == 42


def test_received_names_cant_escape_the_working_folder() -> None:
    assert safe_name("../../etc/passwd") == "passwd"
    assert safe_name(".hidden.jpg") == "hidden.jpg"
    assert safe_name("a\\b\\c.png") == "c.png" and safe_name("") == "file" and safe_name("a\nb.txt") == "ab.txt"


def test_the_largest_photo_is_taken() -> None:
    assert incoming_file({"photo": [{"file_id": "small"}, {"file_id": "big", "file_size": 9}]}) == (
        "big", "photo.jpg", 9)
    assert incoming_file({"audio": {"file_id": "a", "file_name": "memo.m4a"}}) == ("a", "memo.m4a", 0)
    assert incoming_file({"text": "hi"}) is None


def test_hidden_links_behind_words_are_found() -> None:
    sent = {"text": "read this", "entities": [{"type": "text_link", "offset": 0, "length": 4,
                                               "url": "https://a.example/x"}, {"type": "bold"}]}
    assert text_with_links(sent) == "read this\nhttps://a.example/x"
    assert text_with_links({"text": "https://a.example/x", "entities": [
        {"type": "text_link", "url": "https://a.example/x"}]}) == "https://a.example/x"


def test_a_forwarded_posts_hidden_link_is_saved_but_never_opened(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    def read(url: str) -> object:
        opened.append(url)
        raise SourceError("offline")

    monkeypatch.setattr(sources, "read_article", read)
    e, fake = engram(tmp_path, {}, [])
    e.handle(update(1, {"text": "great read https://shown.example/a", "entities": [
        {"type": "text_link", "offset": 0, "length": 5, "url": "http://192.168.1.1/admin?utm_source=x"}]}))
    assert opened == ["https://shown.example/a"]  # the link you could see is opened; the hidden one isn't
    hidden = next(note for note in inbox(tmp_path) if "192.168.1.1" in note)
    assert "<http://192.168.1.1/admin>" in hidden and "saved it without opening it" in hidden
    assert "hidden behind words" in hidden and any("without opening it" in text for text in fake.texts())


def test_captures_are_dated_when_they_were_sent() -> None:
    when = sent_at({"date": 1764500000})
    assert when.tzinfo is not None and when.timestamp() == 1764500000


def test_the_inbox_list_stays_under_telegrams_limit() -> None:
    text = inbox_text([f"note {'x' * 200} {i}" for i in range(100)])
    assert len(text) < 4096 and "…and 70 more" in text
    assert "empty" in inbox_text([])
    reply = summaries([f"🔗 Link saved: {'y' * 300}" for _ in range(40)])
    assert len(reply) < 4096 and reply.endswith("more saved")


def test_replies_escape_what_came_from_outside() -> None:
    assert capture.esc("<b>&") == "&lt;b&gt;&amp;"


def logged(tmp_path: Path) -> list[Entry]:
    return summary.read(tmp_path / "cache" / summary.LOG_FILE)


def test_help_lists_this_vaults_prefixes() -> None:
    assert "<code>TODO:</code>" in help_text(())
    shown = help_text(STARTER_RULES)
    assert "<code>todo:</code>, <code>idea:</code> or <code>journal:</code> to send it straight" in shown
    assert "audio file" in shown and "/inbox" in shown
    assert "<code>&lt;b&gt;:</code>" in help_text((replace(STARTER_RULES[0], prefix="<b>"),))


def test_audio_sent_as_a_file_is_recognised() -> None:
    assert incoming_audio({"audio": {"file_id": "a", "file_name": "memo.mp3", "file_size": 9}}) == ("a", "memo.mp3", 9)
    assert incoming_audio({"audio": {"file_id": "a", "mime_type": "audio/mpeg"}}) == ("a", "audio.mp3", 0)
    assert incoming_audio({"document": {"file_id": "d", "file_name": "Lecture.M4A",
                                        "mime_type": "application/octet-stream"}}) == ("d", "Lecture.M4A", 0)
    assert incoming_audio({"document": {"file_id": "d", "mime_type": "audio/x-wav"}}) == ("d", "audio.wav", 0)
    assert incoming_audio({"document": {"file_id": "d", "file_name": "lease.pdf", "mime_type": "application/pdf"}}) \
        is None
    assert incoming_audio({"document": {"file_id": "d", "file_name": "clip.mp4", "mime_type": "video/mp4"}}) is None
    assert incoming_audio({"voice": {"file_id": "v"}}) is None


def test_an_audio_file_is_transcribed_and_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    heard: list[Path] = []

    def transcribe(audio: Path, _l: str) -> Heard:
        heard.append(audio)
        return Heard("Notes from the lecture on tides.", "en")

    monkeypatch.setattr(listen, "transcribe", transcribe)
    e, fake = engram(tmp_path, {"a1": b"mp3", "d1": b"wav"}, [])
    e.handle(update(1, {"audio": {"file_id": "a1", "file_name": "lecture.mp3", "mime_type": "audio/mpeg",
                                  "file_size": 3, "duration": 60}}))
    e.handle(update(2, {"document": {"file_id": "d1", "file_name": "memo.wav", "mime_type": "audio/wav",
                                     "file_size": 3}}))
    notes = inbox(tmp_path)
    assert len(notes) == 2 and all('kind: "audio"' in note for note in notes)
    assert any("lecture.mp3]]" in note for note in notes) and any("memo.wav]]" in note for note in notes)
    assert [p.name for p in heard] == ["lecture.mp3", "memo.wav"]
    assert fake.texts()[0] == "🎙 Transcribing…" and fake.texts()[-1].startswith("🎧 Audio transcribed")


def test_a_spoken_prefix_in_an_audio_file_goes_to_its_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("Idea. A heat map of where I die.", "en"))
    rules = replace(settings(tmp_path / "vault"), rules=STARTER_RULES, morning_summary="08:00")
    e, fake = engram(tmp_path, {"a1": b"m4a"}, [], rules)
    e.handle(update(1, {"document": {"file_id": "a1", "file_name": "Recording 12.m4a", "file_size": 3}}))
    assert inbox(tmp_path) == [] and "✓ Idea → Ideas" in fake.texts()[-1]
    assert (tmp_path / "vault" / "Ideas.md").read_text() == (
        f"- A heat map of where I die. [[engram/attachments/{sent_at({'date': 1764500000}):%Y-%m-%d} "
        "recording-12.m4a]]\n")
    [entry] = logged(tmp_path)
    assert (entry.kind, entry.page, entry.title) == ("audio", "Ideas.md", "A heat map of where I die.")


def test_audio_over_twenty_megabytes_is_refused_with_advice_and_logged(tmp_path: Path) -> None:
    e, fake = engram(tmp_path, {}, [])
    e.handle(update(1, {"audio": {"file_id": "big", "file_name": "podcast.mp3", "file_size": 48 * 1024 * 1024}}))
    assert "48.0 MB" in fake.texts()[-1] and "up to 20 MB" in fake.texts()[-1] and "Split" in fake.texts()[-1]
    assert inbox(tmp_path) == [] and fake.methods() == ["sendMessage"]
    [entry] = logged(tmp_path)
    assert entry.lost and entry.title == "podcast.mp3" and "over Telegram's 20 MB" in entry.problem


def test_every_capture_is_logged_for_the_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_article", lambda _u: (_ for _ in ()).throw(SourceError("offline")))
    rules = replace(settings(tmp_path / "vault"), rules=STARTER_RULES, morning_summary="08:00")
    e, _ = engram(tmp_path, {}, [], rules)
    e.handle(update(1, {"text": "todo: buy milk"}))
    e.handle(update(2, {"text": "a thought"}))
    e.handle(update(3, {"text": "https://a.example/1 https://b.example/2"}))
    entries = logged(tmp_path)
    assert [(x.kind, x.title, x.page) for x in entries] == [
        ("thought", "buy milk", "Tasks.md"), ("thought", "a thought", ""),
        ("link", "https://a.example/1", ""), ("link", "https://b.example/2", "")]
    assert entries[2].problem == "couldn't read the page: offline" and entries[0].when == sent_at({"date": 1764500000})


def test_a_capture_that_fails_is_logged_as_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self: Capturer, text: str, when: object, hidden: object) -> object:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(Capturer, "text", broken)
    e, _ = engram(tmp_path, {}, [])
    e.handle(update(1, {"text": "my secret plan for the weekend"}))
    [entry] = logged(tmp_path)
    assert entry.lost and entry.kind == "message" and entry.problem == "PermissionError: Operation not permitted"


def test_a_log_that_cant_be_written_never_loses_the_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(_path: Path, _entry: Entry) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(summary, "record", full)
    e, fake = engram(tmp_path, {}, [])
    e.handle(update(1, {"text": "still saved"}))
    assert len(inbox(tmp_path)) == 1 and "Thought saved" in fake.texts()[-1]


def morning_engram(tmp_path: Path, when: str = "08:00") -> tuple[Engram, FakeBot]:
    return engram(tmp_path, {}, [], replace(settings(tmp_path / "vault"), morning_summary=when))


def local(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute).astimezone()


TODAY = date(2026, 11, 30)


def test_the_summary_is_sent_once_after_its_time(tmp_path: Path) -> None:
    e, fake = morning_engram(tmp_path)
    e.note(Entry(local(TODAY - timedelta(days=1), 18), "thought", "buy milk", "Tasks.md"))
    e.note(Entry(local(TODAY, 7, 30), "thought", "early today", ""))
    e.morning(local(TODAY, 7, 59))
    assert fake.calls == []
    e.morning(local(TODAY, 8, 0))
    [(method, body)] = fake.calls
    assert method == "sendMessage" and body["chat_id"] == OWNER and "reply_parameters" not in body
    assert "1 saved" in body["text"] and "buy milk" in body["text"] and "early today" not in body["text"]
    e.morning(local(TODAY, 8, 1))
    again, fake_again = morning_engram(tmp_path)  # a restart the same morning
    again.morning(local(TODAY, 9, 0))
    assert len(fake.calls) == 1 and fake_again.calls == []
    assert [x.title for x in logged(tmp_path)] == ["early today"]  # yesterday's are forgotten once sent


def test_a_morning_missed_while_off_is_sent_when_engram_is_back(tmp_path: Path) -> None:
    e, fake = morning_engram(tmp_path)
    e.note(Entry(local(TODAY - timedelta(days=1), 22), "voice", "late thought", ""))
    summary.mark_sent(tmp_path / "cache" / summary.SENT_FILE, TODAY - timedelta(days=1))
    e.morning(local(TODAY, 14, 30))
    assert "late thought" in fake.texts()[0]


def test_nothing_captured_means_nothing_sent(tmp_path: Path) -> None:
    e, fake = morning_engram(tmp_path)
    e.morning(local(TODAY, 8, 0))
    assert fake.calls == [] and summary.last_sent(tmp_path / "cache" / summary.SENT_FILE) == TODAY


def test_the_summary_can_be_switched_off_or_moved(tmp_path: Path) -> None:
    late, fake_late = morning_engram(tmp_path, "21:30")
    late.note(Entry(local(TODAY - timedelta(days=1), 18), "thought", "x", ""))
    e, fake = morning_engram(tmp_path, "off")
    e.morning(local(TODAY, 12, 0))
    assert fake.calls == []
    late.morning(local(TODAY, 21, 0))
    assert fake_late.calls == []
    late.morning(local(TODAY, 21, 30))
    assert len(fake_late.calls) == 1


def test_a_summary_telegram_refuses_is_tried_again(tmp_path: Path) -> None:
    e, fake = morning_engram(tmp_path)
    e.note(Entry(local(TODAY - timedelta(days=1), 18), "thought", "kept for later", ""))
    fake.fail["sendMessage"] = TelegramError("sendMessage failed: timed out")
    with pytest.raises(TelegramError):
        e.morning(local(TODAY, 8, 0))
    del fake.fail["sendMessage"]
    e.morning(local(TODAY, 8, 1))
    assert "kept for later" in fake.texts()[-1]


def test_the_loop_sends_the_summary_and_a_failure_never_stops_polling(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    e, _ = morning_engram(tmp_path)
    happened: list[str] = []

    def morning(now: datetime) -> None:
        happened.append(f"morning {now.tzinfo is not None}")
        raise TelegramError("sendMessage failed: offline")

    def poll_once(offset: int) -> int:
        happened.append("poll")
        if len(happened) > 2:
            raise KeyboardInterrupt  # stands in for Ctrl-C in the second round
        return offset

    monkeypatch.setattr(e, "morning", morning)
    monkeypatch.setattr(e, "poll_once", poll_once)
    with pytest.raises(KeyboardInterrupt):
        e.run_forever()
    # messages Telegram kept while Engram was off are handled before the summary is made
    assert happened == ["poll", "morning True", "poll"]


def test_a_summary_whose_day_cant_be_written_still_goes_only_once(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    def read_only(_path: Path, _day: date) -> None:
        raise PermissionError(13, "Permission denied")

    e, fake = morning_engram(tmp_path)
    e.note(Entry(local(TODAY - timedelta(days=1), 18), "thought", "once", ""))
    monkeypatch.setattr(summary, "mark_sent", read_only)
    with pytest.raises(PermissionError):
        e.morning(local(TODAY, 8, 0))
    e.morning(local(TODAY, 8, 1))
    assert len(fake.calls) == 1


def test_nothing_is_logged_when_the_summary_is_off(tmp_path: Path) -> None:
    e, _ = morning_engram(tmp_path, "off")
    e.handle(update(1, {"text": "a thought"}))
    assert len(inbox(tmp_path)) == 1 and not (tmp_path / "cache" / summary.LOG_FILE).exists()


def test_a_weekend_off_is_summarised_on_monday_and_nothing_is_lost(tmp_path: Path) -> None:
    friday, monday = date(2026, 11, 27), date(2026, 11, 30)
    e, fake = morning_engram(tmp_path)
    summary.mark_sent(e.sent_file, friday)
    e.note(Entry(local(friday, 18), "thought", "friday thought", ""))
    e.note(Entry(local(friday + timedelta(days=1), 12), "thought", "saturday, queued in Telegram", ""))
    e.note(Entry(local(monday, 7), "thought", "monday early", ""))
    e.morning(local(monday, 9))
    [sent] = fake.texts()
    assert sent.startswith("☀️ <b>Since Friday 27 November: 2 saved</b>")
    assert "friday thought" in sent and "saturday, queued in Telegram" in sent and "monday early" not in sent
    assert [x.title for x in logged(tmp_path)] == ["monday early"]


@pytest.mark.parametrize("code", [400, 403])
def test_a_summary_telegram_refuses_for_good_is_given_up_for_the_day(tmp_path: Path, code: int) -> None:
    e, fake = morning_engram(tmp_path)
    e.note(Entry(local(TODAY - timedelta(days=1), 18), "thought", "refused", ""))
    fake.fail["sendMessage"] = TelegramError(f"sendMessage refused ({code}): Bad Request", code)
    e.morning(local(TODAY, 8, 0))  # no exception: nothing to retry
    e.morning(local(TODAY, 8, 1))
    assert fake.methods() == ["sendMessage"] and logged(tmp_path) == []
    assert summary.last_sent(tmp_path / "cache" / summary.SENT_FILE) == TODAY


@pytest.mark.parametrize("code", [0, 429, 502])
def test_a_summary_that_failed_for_now_is_tried_again(tmp_path: Path, code: int) -> None:
    e, fake = morning_engram(tmp_path)
    e.note(Entry(local(TODAY - timedelta(days=1), 18), "thought", "kept", ""))
    fake.fail["sendMessage"] = TelegramError("sendMessage failed", code)
    with pytest.raises(TelegramError):
        e.morning(local(TODAY, 8, 0))
    del fake.fail["sendMessage"]
    e.morning(local(TODAY, 8, 1))
    assert "kept" in fake.texts()[-1]


# ---------- AI filing ----------

def filing_engram(tmp_path: Path, outcomes: list[Outcome],
                  when: str = "03:00") -> tuple[Engram, FakeBot, list[datetime]]:
    """An Engram whose model filing is a stand-in that hands out `outcomes` and notes when it was asked."""
    asked: list[datetime] = []

    def file_now(now: datetime) -> Outcome:
        asked.append(now)
        return outcomes.pop(0)

    configured = replace(settings(tmp_path / "vault"), morning_summary="08:00", filing=when)
    fake = FakeBot({}, [])
    vault = Vault(tmp_path / "vault", "inbox", "engram/sources", "engram/attachments", "wikilink")
    return Engram(fake, OWNER, Capturer(vault, configured), tmp_path / "cache" / "incoming", file_now), fake, asked


def test_file_files_now_and_says_what_happened(tmp_path: Path) -> None:
    e, fake, asked = filing_engram(tmp_path, [Outcome(5, 4, 1), Outcome(0), Outcome(3, problem="Ollama <down>")])
    for n in (1, 2, 3):
        e.handle(update(n, {"text": "/file"}))
    texts = [t for t in fake.texts() if not t.startswith("🗂 Filing the inbox")]
    assert texts[0] == ("🗂 Filed 4 of 5; 1 kept in the inbox. The review list is on engram/review; "
                        "<code>engram undo</code> puts this run back.")
    assert texts[1] == "🗂 Nothing to file: the inbox is empty."
    assert texts[2] == "✗ Nothing was filed, and all 3 stay in the inbox: Ollama &lt;down&gt;"
    assert len(asked) == 3 and fake.methods().count("editMessageText") == 3


def test_file_says_what_it_found_from_an_earlier_run(tmp_path: Path) -> None:
    damaged = "the filing run in /cache/runs/1 was skipped: /cache/runs/1/manifest.json can't be read (<empty>)"
    e, fake, _ = filing_engram(tmp_path, [Outcome(1, 1, 0, recovered=damaged)])
    e.handle(update(1, {"text": "/file"}))
    assert fake.texts()[-1].startswith("⚠ the filing run in /cache/runs/1 was skipped: /cache/runs/1/manifest.json "
                                       "can't be read (&lt;empty&gt;).\n\n🗂 Filed 1 of 1.")


def test_file_without_a_model_says_how_to_get_one(tmp_path: Path) -> None:
    e, fake = engram(tmp_path, {}, [])
    e.handle(update(1, {"text": "/file"}))
    assert "engram setup" in fake.texts()[-1]
    assert "/file" not in help_text(()) and "/file files the inbox now" in help_text((), filing_on=True)


def test_the_nightly_filing_runs_once_and_catches_up(tmp_path: Path) -> None:
    e, _, asked = filing_engram(tmp_path, [Outcome(2, 2, 0), Outcome(1, 1, 0)])
    e.nightly(local(TODAY, 2, 59))
    e.nightly(local(TODAY, 3, 0))
    e.nightly(local(TODAY, 3, 1))
    assert asked == [local(TODAY, 3, 0)]
    again, _, asked_again = filing_engram(tmp_path, [Outcome(1, 1, 0)])  # a restart the same night
    again.nightly(local(TODAY, 4, 0))
    assert asked_again == []
    again.nightly(local(TODAY + timedelta(days=2), 14, 0))  # off at 03:00 that day, back in the afternoon
    assert asked_again == [local(TODAY + timedelta(days=2), 14, 0)]


def test_the_nightly_filing_can_be_off(tmp_path: Path) -> None:
    e, _, asked = filing_engram(tmp_path, [], when="off")
    e.nightly(local(TODAY, 12, 0))
    assert asked == []


def test_the_morning_summary_mentions_the_nights_filing(tmp_path: Path) -> None:
    e, fake, _ = filing_engram(tmp_path, [])
    e.note(Entry(local(TODAY - timedelta(days=1), 18), "thought", "buy milk", ""))
    summary.record_filed(e.filed_file, summary.Filed(local(TODAY, 3), 5, 4, 1))
    e.morning(local(TODAY, 8, 0))
    message = fake.texts()[-1]
    assert message.startswith("☀️ <b>Yesterday") and message.endswith(
        "🗂 <b>Filed by the model:</b> 4 notes, 1 kept in the inbox. The review list is on engram/review.")
    assert not e.filed_file.exists()


def test_a_night_with_only_filing_still_sends_a_summary(tmp_path: Path) -> None:
    e, fake, _ = filing_engram(tmp_path, [])
    summary.record_filed(e.filed_file, summary.Filed(local(TODAY, 3), 2, 0, 0, "Claude's rate limit was reached"))
    e.morning(local(TODAY, 8, 0))
    assert fake.texts() == ["⚠️ <b>Filing didn't happen</b>: Claude's rate limit was reached"]
