import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engram import vault as vault_module
from engram.vault import Capture, Vault, append_to, frontmatter, gap, slug, timestamp, write_new

WHEN = datetime(2026, 11, 25, 16, 30, 5, tzinfo=timezone(timedelta(hours=1)))


def make(root: Path, link_style: str) -> Vault:
    return Vault(root, "inbox", "engram/sources", "engram/attachments", link_style)


def test_names_are_safe_and_readable() -> None:
    assert slug("Café — My Plan: v2!", 60) == "cafe-my-plan-v2"
    assert slug("???", 60) == "capture" and len(slug("word " * 40, 60)) <= 60


def test_frontmatter_keeps_colons_quotes_and_newlines_as_text() -> None:
    text = frontmatter({"title": 'Why "focus": a guide\n# not a heading', "source": "https://x.com/a?b=1", "e": ""})
    assert 'title: "Why \\"focus\\": a guide # not a heading"' in text and 'source: "https://x.com/a?b=1"' in text
    assert "\ne:" not in text  # empty values are left out


def test_times_carry_their_offset() -> None:
    assert timestamp(WHEN) == "2026-11-25T16:30:05+01:00"


def test_nothing_is_ever_replaced(tmp_path: Path) -> None:
    first = write_new(tmp_path / "note.md", b"one")
    second = write_new(tmp_path / "note.md", b"two")
    third = write_new(tmp_path / "note.md", b"three")
    assert [p.name for p in (first, second, third)] == ["note.md", "note (2).md", "note (3).md"]
    assert (first.read_bytes(), second.read_bytes()) == (b"one", b"two")
    assert not list(tmp_path.glob(".*"))  # no hidden working files left behind


def test_drives_without_hard_links_still_never_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_links(_src: object, _dst: object) -> None:
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(os, "link", no_links)
    write_new(tmp_path / "a.md", b"one")
    second = write_new(tmp_path / "a.md", b"two")
    assert second.name == "a (2).md" and (tmp_path / "a.md").read_bytes() == b"one"
    assert not list(tmp_path.glob(".*"))


def test_a_failed_write_leaves_nothing_half_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(_partial: Path, _target: Path) -> Path:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(vault_module, "settle", full_disk)
    with pytest.raises(OSError):
        write_new(tmp_path / "a.md", b"data")
    assert not list(tmp_path.iterdir())


def test_a_note_embeds_images_and_links_sources_as_wikilinks(tmp_path: Path) -> None:
    v = make(tmp_path, "wikilink")
    shot = tmp_path / "shot.PNG"
    shot.write_bytes(b"png")
    image = v.save_attachment(shot, WHEN)
    full = v.save_source(Capture("article", "Deep Work", "", {"source": "https://a.b"}), "Full text.", WHEN)
    note = v.save_note(Capture("article", "Deep Work", "An excerpt.", {"source": "https://a.b"}), WHEN, [full, image])
    text = note.read_text()
    assert note.parent == tmp_path / "inbox" and note.name == "2026-11-25 163005 deep-work.md"
    assert text.startswith('---\nkind: "article"\ncaptured: "2026-11-25T16:30:05+01:00"\nsource: "https://a.b"\n')
    assert "- [[engram/sources/2026-11-25 deep-work.md]]" in text
    assert "- ![[engram/attachments/2026-11-25 shot.png]]" in text
    assert "Full text." in full.read_text() and image.read_bytes() == b"png"


def test_markdown_links_are_relative_and_escaped(tmp_path: Path) -> None:
    v = make(tmp_path, "markdown")
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    note = v.save_note(Capture("image", "Shot", ""), WHEN, [v.save_attachment(shot, WHEN)])
    assert "![2026-11-25 shot.png](../engram/attachments/2026-11-25%20shot.png)" in note.read_text()


def test_pending_lists_only_engrams_own_notes(tmp_path: Path) -> None:
    v = make(tmp_path, "wikilink")
    assert v.pending() == []
    v.save_note(Capture("thought", "Buy milk", "Buy milk"), WHEN, [])
    (tmp_path / "inbox" / "mine.md").write_text("# My own note\n")
    assert v.pending() == ["Buy milk"]


def test_pages_are_only_ever_appended_to(tmp_path: Path) -> None:
    page = tmp_path / "Tasks.md"
    page.write_text("# Tasks\n\n- [x] done already")  # no line break at the end
    before = page.stat().st_ino
    append_to(page, "- [ ] one\n", paragraph=False)
    append_to(page, "- [ ] two\n", paragraph=False)
    assert page.read_text() == "# Tasks\n\n- [x] done already\n- [ ] one\n- [ ] two\n"
    assert page.stat().st_ino == before  # the same file, as an editor holding it open sees it


def test_entries_are_kept_a_blank_line_apart(tmp_path: Path) -> None:
    page = tmp_path / "Journal" / "2026-11-30.md"
    append_to(page, "**07:05** One.\n", paragraph=True)
    append_to(page, "**09:10** Two.\n", paragraph=True)
    assert page.read_text() == "**07:05** One.\n\n**09:10** Two.\n"
    assert gap(b"", True) == b"" and gap(b"x", True) == b"\n\n" and gap(b"x\n\n", True) == b""


def test_a_new_page_appears_whole_even_without_hard_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_links(_src: object, _dst: object) -> None:
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(os, "link", no_links)
    append_to(tmp_path / "Ideas.md", "- one\n", paragraph=False)
    assert (tmp_path / "Ideas.md").read_text() == "- one\n" and not list(tmp_path.glob(".*"))


def test_a_folder_in_the_way_is_an_error_not_a_lost_line(tmp_path: Path) -> None:
    (tmp_path / "Tasks.md").mkdir()
    with pytest.raises(OSError):
        append_to(tmp_path / "Tasks.md", "- [ ] x\n", paragraph=False)
