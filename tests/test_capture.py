from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engram import listen, ocr, sources
from engram.capture import MAX_LINKS, Capturer, plain, prefix_of, spoken_prefix, title_from
from engram.config import STARTER_RULES
from engram.listen import Heard, ListenError
from engram.ocr import OcrError
from engram.sources import Article, Post, SourceError, Video
from engram.vault import Vault
from tests.fakes import settings

WHEN = datetime(2026, 11, 25, 9, 0, tzinfo=timezone(timedelta(hours=1)))


def capturer(tmp_path: Path) -> Capturer:
    return Capturer(Vault(tmp_path, "inbox", "engram/sources", "engram/attachments", "wikilink"), settings(tmp_path))


def with_rules(tmp_path: Path, link_style: str = "wikilink") -> Capturer:
    """A capturer with the starter prefixes: todo -> Tasks, idea -> Ideas, journal -> Journal/{date}."""
    return Capturer(Vault(tmp_path, "inbox", "engram/sources", "engram/attachments", link_style),
                    replace(settings(tmp_path), rules=STARTER_RULES))


def notes(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "inbox").glob("*.md"))


def offline(_url: str) -> Article:
    raise SourceError("offline")


def test_a_thought_is_a_note_with_frontmatter(tmp_path: Path) -> None:
    [saved] = capturer(tmp_path).text("Remember: the bank closes early on Friday", WHEN)
    text = saved.note.read_text()
    assert text.startswith('---\nkind: "thought"\ncaptured: "2026-11-25T09:00:00+01:00"\n')
    assert "# Remember: the bank closes early on Friday" in text and "Thought saved" in saved.summary
    assert "prefix" not in text


@pytest.mark.parametrize(("typed", "prefix", "title"), [
    ("TODO: call the bank\nabout the card", "todo", "call the bank"),
    ("idea:   a heatmap of deaths", "idea", "a heatmap of deaths"),
    ("Journal: calm day", "journal", "calm day"),
    ("todo list for later", "", "todo list for later"),
])
def test_prefixes_are_recorded_in_frontmatter_and_kept_in_the_text(tmp_path: Path, typed: str, prefix: str,
                                                                    title: str) -> None:
    [saved] = capturer(tmp_path).text(typed, WHEN)
    text = saved.note.read_text()
    assert prefix_of(typed) == prefix and f"# {title}" in text
    assert (f'prefix: "{prefix}"' in text) == bool(prefix) and typed.split("\n")[0] in text


def test_titles_are_cut_at_a_word() -> None:
    assert title_from("word " * 30, 20) == "word word word word…"
    assert title_from("TODO:", 70) == "Untitled"


def test_an_article_saves_its_full_text_beside_the_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = "**Deep work** is focus. " * 50
    monkeypatch.setattr(sources, "read_article", lambda _url: Article("Deep Work", "Cal", "Blog", "2020-01-01", text))
    [saved] = capturer(tmp_path).text("IDEA: try this https://blog.example/deep?utm_source=tg", WHEN)
    note = saved.note.read_text()
    assert 'source: "https://blog.example/deep"' in note and 'prefix: "idea"' in note and 'author: "Cal"' in note
    assert "IDEA: try this\n" in note and "> Deep work is focus." in note
    assert "[[engram/sources/2026-11-25 deep-work.md]]" in note
    full = (tmp_path / "engram" / "sources" / "2026-11-25 deep-work.md").read_text()
    assert full.count("**Deep work**") == 50 and 'source: "https://blog.example/deep"' in full
    assert "Article saved: <b>Deep Work</b> · 200 words" in saved.summary


def test_a_link_with_words_keeps_the_words_as_your_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_post", lambda _url: Post("jack", "just setting up my twttr"))
    [saved] = capturer(tmp_path).text("first tweet ever https://x.com/jack/status/20?s=46&t=abc", WHEN)
    note = saved.note.read_text()
    assert "**My note:** first tweet ever" in note and "> just setting up my twttr" in note
    assert 'kind: "x-post"' in note and 'source: "https://x.com/jack/status/20"' in note and "jack" in saved.summary


def test_a_video_saves_its_captions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_video", lambda _u, _l: Video("Talk", "Chan", 600, "Guten Tag zusammen", "de"))
    [saved] = capturer(tmp_path).text("https://youtu.be/abc?si=share", WHEN)
    note = saved.note.read_text()
    assert 'source: "https://youtu.be/abc"' in note and 'captions: "de"' in note and "Chan · 10 min" in note
    assert "Guten Tag zusammen" in next((tmp_path / "engram" / "sources").glob("*.md")).read_text()
    assert "captions saved" in saved.summary


def test_a_video_without_captions_is_still_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_video", lambda _u, _l: Video("Clip", "Chan", 30, None, ""))
    [saved] = capturer(tmp_path).text("https://youtu.be/abc", WHEN)
    assert "no captions" in saved.summary and not (tmp_path / "engram" / "sources").exists()


def test_a_link_that_cant_be_read_is_still_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def paywall(_url: str) -> Article:
        raise SourceError("the site refused (403)")

    monkeypatch.setattr(sources, "read_article", paywall)
    [saved] = capturer(tmp_path).text("must read https://news.example/story", WHEN)
    note = saved.note.read_text()
    assert 'kind: "link"' in note and "<https://news.example/story>" in note and "must read" in note
    assert "couldn't read the page" in saved.summary


def test_an_unexpected_failure_still_saves_the_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_url: str) -> Article:
        raise LookupError("made-up")

    monkeypatch.setattr(sources, "read_article", broken)
    [saved] = capturer(tmp_path).text("https://example.com/post", WHEN)
    assert "https://example.com/post" in saved.note.read_text() and "unexpected" in saved.summary


def test_two_links_become_two_captures_and_a_repeat_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_article", offline)
    saved = capturer(tmp_path).text("https://a.example/1 https://b.example/2 https://a.example/1?utm_source=x", WHEN)
    assert len(saved) == 2 and len(notes(tmp_path)) == 2


def test_only_the_first_few_links_of_a_message_are_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    def read(url: str) -> Article:
        opened.append(url)
        raise SourceError("offline")

    monkeypatch.setattr(sources, "read_article", read)
    links = [f"https://site{n}.example/page" for n in range(8)]
    saved = capturer(tmp_path).text("all of these " + " ".join(links), WHEN)
    assert opened == links[:MAX_LINKS] and len(saved) == 8 and len(notes(tmp_path)) == 8
    for later in saved[MAX_LINKS:]:
        note = later.note.read_text()
        assert "saved it without opening it: only the first 5 links" in note and later.problem == ""


def test_overlapping_links_leave_no_scraps_in_the_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_article", offline)
    saved = capturer(tmp_path).text("compare https://a.example/c and https://a.example/c/d", WHEN)
    assert all("/d" not in s.note.read_text().split("**My note:**")[1].split("\n")[0] for s in saved)


def test_excerpts_are_plain_words_without_markdown() -> None:
    assert plain("# Title\n**Practice** is [learning](https://w.org/L) by `doing` | again") == (
        "Practice is learning by doing again")
    assert plain("see [Engram](https://w.org/wiki/Engram_(neuropsychology)) now") == "see Engram now"


def test_a_voice_note_keeps_its_recording_language_and_caption(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("Idea, a heatmap of deaths", "en"))
    audio = tmp_path / "voice.oga"
    audio.write_bytes(b"opus")
    saved = capturer(tmp_path).voice(audio, "for the tracker", WHEN)
    note = saved.note.read_text()
    assert "**My note:** for the tracker" in note and "IDEA: A heatmap of deaths" in note
    assert 'prefix: "idea"' in note and 'language: "en"' in note and "# A heatmap of deaths" in note
    assert "[[engram/attachments/2026-11-25 voice.oga]]" in note


def test_a_voice_note_that_cant_be_heard_keeps_the_recording(tmp_path: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    def deaf(_a: Path, _l: str) -> Heard:
        raise ListenError("FFmpeg isn't installed (brew install ffmpeg)")

    monkeypatch.setattr(listen, "transcribe", deaf)
    audio = tmp_path / "voice.oga"
    audio.write_bytes(b"opus")
    saved = capturer(tmp_path).voice(audio, "", WHEN)
    note = saved.note.read_text()
    assert "# Voice note" in note and "brew install ffmpeg" in note and "voice.oga]]" in note
    assert "couldn't transcribe" in saved.summary


@pytest.mark.parametrize(("heard", "written"), [
    ("To do, pack my camera equipment.", "TODO: Pack my camera equipment."),
    ("Todo. call the bank", "TODO: Call the bank"),
    ("Idea: a heatmap of deaths", "IDEA: A heatmap of deaths"),
    ("Journal - today was calm", "JOURNAL: Today was calm"),
    ("I have an idea for later", "I have an idea for later"),  # only at the very start
])
def test_spoken_prefixes_become_written_ones(heard: str, written: str) -> None:
    assert spoken_prefix(heard) == written


def test_a_screenshot_is_saved_embedded_with_its_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr, "read_text", lambda _p, _l: "Meeting moved to Friday\nBring the report")
    shot = tmp_path / "photo.jpg"
    shot.write_bytes(b"jpeg")
    saved = capturer(tmp_path).file(shot, "", WHEN)
    note = saved.note.read_text()
    assert 'kind: "image"' in note and "# Meeting moved to Friday" in note and "> Bring the report" in note
    assert "![[engram/attachments/2026-11-25 photo.jpg]]" in note and "read 7 words" in saved.summary


def test_an_image_whose_text_cant_be_read_is_still_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def blind(_p: Path, _l: str) -> str:
        raise OcrError("Tesseract isn't installed (sudo apt install tesseract-ocr)")

    monkeypatch.setattr(ocr, "read_text", blind)
    shot = tmp_path / "photo.jpg"
    shot.write_bytes(b"jpeg")
    saved = capturer(tmp_path).file(shot, "TODO: frame this", WHEN)
    note = saved.note.read_text()
    assert "# frame this" in note and 'prefix: "todo"' in note and "apt install tesseract-ocr" in note
    assert "![[" in note


def test_any_other_file_is_saved_and_linked(tmp_path: Path) -> None:
    pdf = tmp_path / "Lease Agreement.pdf"
    pdf.write_bytes(b"%PDF")
    saved = capturer(tmp_path).file(pdf, "", WHEN)
    note = saved.note.read_text()
    assert 'kind: "file"' in note and "# Lease Agreement.pdf" in note
    assert "- [[engram/attachments/2026-11-25 lease-agreement.pdf]]" in note and "File saved" in saved.summary


def test_odd_characters_are_escaped_in_the_reply(tmp_path: Path) -> None:
    [saved] = capturer(tmp_path).text("a <b>bold</b> & risky thought", WHEN)
    assert "&lt;b&gt;bold&lt;/b&gt; &amp; risky" in saved.summary


def recording(tmp_path: Path, name: str = "voice.oga") -> Path:
    audio = tmp_path / name
    audio.write_bytes(b"opus")
    return audio


def test_a_prefixed_thought_is_a_line_on_its_page_and_not_a_note(tmp_path: Path) -> None:
    c = with_rules(tmp_path)
    [first] = c.text("Todo: renew the passport", WHEN)
    [second] = c.text("TODO : book the dentist\nbefore March", WHEN)
    assert (tmp_path / "Tasks.md").read_text() == "- [ ] renew the passport\n- [ ] book the dentist before March\n"
    assert notes(tmp_path) == [] and first.note == tmp_path / "Tasks.md"
    assert first.summary == "✓ Todo → Tasks: “renew the passport”"
    assert (first.kind, first.title, first.page) == ("thought", "renew the passport", "Tasks.md")
    assert second.page == "Tasks.md"


def test_a_journal_entry_goes_to_todays_page_with_its_time(tmp_path: Path) -> None:
    [saved] = with_rules(tmp_path).text("journal: calm day.\n\nSlept well.", WHEN)
    page = tmp_path / "Journal" / "2026-11-25.md"
    assert page.read_text() == "**09:00** calm day.\n\nSlept well.\n"
    assert "✓ Journal → Journal/2026-11-25" in saved.summary


def test_a_prefix_with_nothing_after_it_stays_an_inbox_note(tmp_path: Path) -> None:
    [saved] = with_rules(tmp_path).text("todo:", WHEN)
    assert saved.page == "" and len(notes(tmp_path)) == 1 and not (tmp_path / "Tasks.md").exists()


def test_without_rules_a_prefix_is_only_marked_as_in_phase_one(tmp_path: Path) -> None:
    [saved] = capturer(tmp_path).text("todo: buy milk", WHEN)
    assert 'prefix: "todo"' in saved.note.read_text() and not (tmp_path / "Tasks.md").exists()


def test_a_prefix_nobody_configured_goes_to_the_inbox(tmp_path: Path) -> None:
    c = Capturer(Vault(tmp_path, "inbox", "engram/sources", "engram/attachments", "wikilink"),
                 replace(settings(tmp_path), rules=STARTER_RULES[:1]))
    [saved] = c.text("journal: calm day", WHEN)
    assert saved.page == "" and 'prefix: "journal"' in saved.note.read_text()


def test_a_prefixed_link_saves_its_source_and_the_line_links_it(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_article", lambda _url: Article("Deep Work", "Cal", "Blog", "", "Focus. " * 9))
    [saved] = with_rules(tmp_path).text("idea: read before Monday https://blog.example/deep?utm_source=tg", WHEN)
    assert (tmp_path / "Ideas.md").read_text() == (
        "- read before Monday — Deep Work <https://blog.example/deep> "
        "[[engram/sources/2026-11-25 deep-work.md]]\n")
    assert (tmp_path / "engram" / "sources" / "2026-11-25 deep-work.md").exists() and notes(tmp_path) == []
    assert saved.summary.startswith("📰 Article saved: <b>Deep Work</b>") and saved.summary.endswith("✓ Idea → Ideas")


def test_markdown_links_from_a_page_in_a_folder_are_relative(tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_video", lambda _u, _l: Video("Talk", "Chan", 600, "Hello there", "en"))
    with_rules(tmp_path, "markdown").text("journal: watched https://youtu.be/abc", WHEN)
    entry = (tmp_path / "Journal" / "2026-11-25.md").read_text()
    assert entry == ("**09:00** watched — Talk <https://youtu.be/abc>\n\n"
                     "[2026-11-25 talk.md](../engram/sources/2026-11-25%20talk.md)\n")


def test_a_prefixed_link_that_cant_be_read_still_gets_its_line(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "read_article", offline)
    [saved] = with_rules(tmp_path).text("todo: https://news.example/story", WHEN)
    assert (tmp_path / "Tasks.md").read_text() == "- [ ] <https://news.example/story>\n"
    assert saved.problem == "couldn't read the page: offline" and "✓ Todo → Tasks" in saved.summary


def test_a_spoken_prefix_sends_a_voice_note_to_its_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("To do, call the bank about the card.", "en"))
    saved = with_rules(tmp_path).voice(recording(tmp_path), "", WHEN)
    assert (tmp_path / "Tasks.md").read_text() == (
        "- [ ] Call the bank about the card. [[engram/attachments/2026-11-25 voice.oga]]\n")
    assert notes(tmp_path) == [] and saved.kind == "voice" and "✓ Todo → Tasks" in saved.summary


def test_a_captions_prefix_wins_and_the_transcript_is_the_entry(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("Idea, this is not an idea rule.", "en"))
    with_rules(tmp_path).voice(recording(tmp_path), "Journal: on the walk", WHEN)
    assert (tmp_path / "Journal" / "2026-11-25.md").read_text() == (
        "**09:00** on the walk — Idea, this is not an idea rule.\n\n[[engram/attachments/2026-11-25 voice.oga]]\n")
    assert not (tmp_path / "Ideas.md").exists()


def test_ordinary_speech_still_goes_to_the_inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("To do list for the week is long.", "en"))
    saved = with_rules(tmp_path).voice(recording(tmp_path), "", WHEN)
    assert saved.page == "" and len(notes(tmp_path)) == 1


def test_a_prefixed_recording_that_cant_be_heard_is_still_filed(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    def deaf(_a: Path, _l: str) -> Heard:
        raise ListenError("FFmpeg isn't installed (brew install ffmpeg)")

    monkeypatch.setattr(listen, "transcribe", deaf)
    saved = with_rules(tmp_path).voice(recording(tmp_path), "todo: listen again", WHEN)
    assert (tmp_path / "Tasks.md").read_text() == (
        "- [ ] listen again — _(not transcribed: FFmpeg isn't installed (brew install ffmpeg))_ "
        "[[engram/attachments/2026-11-25 voice.oga]]\n")
    assert saved.problem.startswith("couldn't transcribe it") and "couldn't transcribe" in saved.summary


def test_an_audio_file_is_transcribed_like_a_voice_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("Notes from the lecture on tides.", "en"))
    saved = capturer(tmp_path).voice(recording(tmp_path, "Lecture 3.m4a"), "", WHEN, kind="audio")
    note = saved.note.read_text()
    assert 'kind: "audio"' in note and "Notes from the lecture on tides." in note and 'language: "en"' in note
    assert "[[engram/attachments/2026-11-25 lecture-3.m4a]]" in note
    assert saved.summary.startswith("🎧 Audio transcribed:") and saved.kind == "audio"


def test_an_audio_file_that_cant_be_heard_keeps_its_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def deaf(_a: Path, _l: str) -> Heard:
        raise ListenError("I couldn't hear any words in it")

    monkeypatch.setattr(listen, "transcribe", deaf)
    saved = capturer(tmp_path).voice(recording(tmp_path, "song.mp3"), "", WHEN, kind="audio")
    assert "# song.mp3" in saved.note.read_text() and saved.summary.startswith("🎧 Recording saved")


def test_a_prefixed_image_and_file_link_their_attachment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr, "read_text", lambda _p, _l: "Gate B12")
    c = with_rules(tmp_path)
    c.file(recording(tmp_path, "photo.jpg"), "todo: frame this", WHEN)
    c.file(recording(tmp_path, "lease.pdf"), "TODO: sign it", WHEN)
    c.file(recording(tmp_path, "scan.pdf"), "todo:", WHEN)
    assert (tmp_path / "Tasks.md").read_text() == (
        "- [ ] frame this ![[engram/attachments/2026-11-25 photo.jpg]]\n"
        "- [ ] sign it [[engram/attachments/2026-11-25 lease.pdf]]\n"
        "- [ ] scan.pdf [[engram/attachments/2026-11-25 scan.pdf]]\n")
    assert notes(tmp_path) == []


def test_a_page_that_cant_be_written_sends_the_capture_to_the_inbox(tmp_path: Path) -> None:
    (tmp_path / "Tasks.md").mkdir()  # a folder where the page should be
    [saved] = with_rules(tmp_path).text("todo: buy milk", WHEN)
    assert saved.page == "" and saved.note.parent == tmp_path / "inbox" and "buy milk" in saved.note.read_text()
    assert "couldn't add it to Tasks.md" in saved.summary and "in the inbox instead" in saved.summary
    assert saved.problem.startswith("couldn't add it to Tasks.md")


def test_hostile_text_stays_text_on_the_page(tmp_path: Path) -> None:
    c = with_rules(tmp_path)
    c.text("todo: ../../etc/passwd\n- [x] fake done\x00\u202e", WHEN)
    [loud] = c.text("todo: <b>bold</b> " + "word " * 5000, WHEN)
    assert "&lt;b&gt;bold&lt;/b&gt;" in loud.summary and len(loud.summary) < 200
    lines = (tmp_path / "Tasks.md").read_text().splitlines()
    assert lines[0] == "- [ ] ../../etc/passwd - [x] fake done\u202e" and len(lines) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Tasks.md"]


def test_a_page_the_system_refuses_outright_still_keeps_the_capture(tmp_path: Path) -> None:
    from engram.config import Rule  # a page that slipped past the config's checks, as a direct Settings could
    c = Capturer(Vault(tmp_path, "inbox", "engram/sources", "engram/attachments", "wikilink"),
                 replace(settings(tmp_path), rules=(Rule("todo", "Tasks\x00", "task"),)))
    [saved] = c.text("todo: pay rent", WHEN)
    assert saved.page == "" and "pay rent" in saved.note.read_text() and "in the inbox instead" in saved.summary
    assert "ValueError" in saved.problem


LONG = " ".join(f"word{i}" for i in range(300)) + "."


def test_a_long_recording_on_a_task_line_is_cut_and_kept_whole_as_a_source(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("To do, " + LONG, "en"))
    saved = with_rules(tmp_path).voice(recording(tmp_path, "lecture.m4a"), "", WHEN, kind="audio")
    [line] = (tmp_path / "Tasks.md").read_text().splitlines()
    assert line.startswith("- [ ] Word0 word1") and "word39… " in line and "word40" not in line
    [source] = (tmp_path / "engram" / "sources").glob("*.md")
    assert line.endswith(f"[[engram/attachments/2026-11-25 lecture.m4a]] [[engram/sources/{source.name}]]")
    assert "word299." in source.read_text() and 'kind: "audio"' in source.read_text() and saved.page == "Tasks.md"


def test_a_long_recording_in_a_journal_stays_whole_on_the_page(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listen, "transcribe", lambda _a, _l: Heard("Journal. " + LONG, "en"))
    with_rules(tmp_path).voice(recording(tmp_path), "", WHEN)
    assert "word299." in (tmp_path / "Journal" / "2026-11-25.md").read_text()
    assert not (tmp_path / "engram" / "sources").exists()
