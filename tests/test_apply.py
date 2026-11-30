"""Snapshot, apply, roll back and undo: a run changes the vault whole, or not at all."""
from __future__ import annotations

import fcntl
import json
import os
import stat
from pathlib import Path

import pytest

from engram import apply
from engram.apply import ApplyError, Step
from engram.vault import create_exactly

STARTED = "2026-11-30T03:00:00+01:00"


def tree(root: Path) -> dict[str, bytes | None]:
    """Everything in a folder, byte for byte: files with their bytes, folders as None."""
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None) for p in root.rglob("*")}


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "inbox").mkdir(parents=True)
    (root / "inbox" / "a.md").write_bytes(b"---\nvia: \"engram\"\n---\n\n# A\n")
    (root / "Reading.md").write_bytes("# Reading\n\n- old — café\r\n".encode())  # odd bytes stay odd
    (root / "Ideas.md").write_bytes(b"- an idea")  # no line break at the end
    return root


def steps() -> list[Step]:
    return [
        Step("append", "Reading.md", b"- new\n"),
        Step("create", "Topics/Deep/Focus.md", b"# Focus\n"),
        Step("append", "Topics/Deep/Focus.md", b"- more\n", paragraph=True),
        Step("append", "Ideas.md", b"- another\n"),
        Step("move", "engram/filed/2026-11/a.md", b"moved", source="inbox/a.md"),
        Step("append", "engram/review.md", b"## run\n", paragraph=True, undoable=False),
    ]


def test_a_run_applies_every_step_and_remembers_how_it_left_things(vault: Path, tmp_path: Path) -> None:
    run = tmp_path / "runs" / "1"
    manifest = apply.apply(vault, steps(), run, STARTED)
    assert manifest.state == apply.APPLIED and stat.S_IMODE(run.stat().st_mode) == 0o700
    assert (vault / "Reading.md").read_bytes().endswith(b"\r\n- new\n")
    assert (vault / "Topics/Deep/Focus.md").read_bytes() == b"# Focus\n\n- more\n"
    assert (vault / "Ideas.md").read_bytes() == b"- an idea\n- another\n"
    assert not (vault / "inbox/a.md").exists() and (vault / "engram/filed/2026-11/a.md").read_bytes() == b"moved"
    saved = apply.load(run)
    assert {r.path: r.existed for r in saved.records} == {
        "Reading.md": True, "Topics/Deep/Focus.md": False, "Ideas.md": True, "inbox/a.md": True,
        "engram/filed/2026-11/a.md": False, "engram/review.md": False}
    assert saved.folders == ["Topics", "Topics/Deep", "engram", "engram/filed", "engram/filed/2026-11"]
    assert all(r.after for r in saved.records if r.path != "inbox/a.md")


@pytest.mark.parametrize("fails_at", range(6))
def test_a_failure_at_any_step_puts_the_vault_back_byte_for_byte(vault: Path, tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch,
                                                                 fails_at: int) -> None:
    before = tree(vault)
    real, done = apply.perform, list[Step]()

    def flaky(root: Path, step: Step) -> None:
        if len(done) == fails_at:
            if step.kind == "move":  # half done: the copy is made, the inbox note not yet removed
                create_exactly(root / step.path, step.data)
            raise OSError(28, "No space left on device")
        real(root, step)
        done.append(step)

    monkeypatch.setattr(apply, "perform", flaky)
    with pytest.raises(ApplyError, match="No space left on device; everything was put back as it was"):
        apply.apply(vault, steps(), tmp_path / "runs" / "1", STARTED)
    assert tree(vault) == before
    assert apply.load(tmp_path / "runs" / "1").state == apply.ROLLED_BACK


def test_a_folder_something_else_moved_into_is_left_alone(vault: Path, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    real = apply.perform

    def crowded(root: Path, step: Step) -> None:
        real(root, step)
        if step.kind == "create":
            (root / "Topics" / "yours.md").write_text("written meanwhile")
            raise OSError("boom")

    monkeypatch.setattr(apply, "perform", crowded)
    with pytest.raises(ApplyError):
        apply.apply(vault, steps(), tmp_path / "runs" / "1", STARTED)
    assert (vault / "Topics" / "yours.md").read_text() == "written meanwhile"
    assert not (vault / "Topics" / "Deep").exists()


def test_a_run_cut_off_midway_is_put_back_before_the_next(vault: Path, tmp_path: Path) -> None:
    before = tree(vault)
    runs = tmp_path / "runs"
    apply.prepare(vault, steps(), runs / "1", STARTED)
    for step in steps()[:4]:  # the power went off here
        apply.perform(vault, step)
    assert "was cut off, so it was put back" in apply.recover(vault, runs)
    assert tree(vault) == before and apply.recover(vault, runs) == ""


def test_undo_puts_the_run_back_but_keeps_the_review_page(vault: Path, tmp_path: Path) -> None:
    before = tree(vault)
    apply.apply(vault, steps(), tmp_path / "runs" / "1", STARTED)
    review = (vault / "engram/review.md").read_bytes()
    (vault / "engram/review.md").write_bytes(review.replace(b"## run", b"## run [x] ticked"))
    assert apply.undo(vault, tmp_path / "runs" / "1").state == apply.UNDONE
    after = tree(vault)
    assert after.pop("engram/review.md") == b"## run [x] ticked\n"
    assert after == {**before, "engram": None}
    with pytest.raises(ApplyError, match="was undone; there's nothing to undo"):
        apply.undo(vault, tmp_path / "runs" / "1")


@pytest.mark.parametrize("edit", [
    lambda v: (v / "Reading.md").write_bytes((v / "Reading.md").read_bytes() + b"- added by hand\n"),
    lambda v: (v / "Topics/Deep/Focus.md").write_text("rewritten"),
    lambda v: (v / "engram/filed/2026-11/a.md").unlink(),
    lambda v: (v / "inbox/a.md").write_text("a new note where the old one was"),
])
def test_undo_never_throws_away_an_edit_made_since(vault: Path, tmp_path: Path, edit: object) -> None:
    apply.apply(vault, steps(), tmp_path / "runs" / "1", STARTED)
    edit(vault)  # type: ignore[operator]
    changed = tree(vault)
    with pytest.raises(ApplyError, match="changed after the run"):
        apply.undo(vault, tmp_path / "runs" / "1")
    assert tree(vault) == changed


def test_only_the_last_ten_runs_keep_their_copies(tmp_path: Path) -> None:
    for n in range(13):
        (tmp_path / f"2026113{n:02d}").mkdir()
        (tmp_path / f"2026113{n:02d}" / apply.MANIFEST).write_text("{}")
    apply.prune(tmp_path)
    assert [p.name for p in apply.runs_in(tmp_path)] == [f"2026113{n:02d}" for n in range(3, 13)]


def test_creating_exactly_never_takes_a_name_that_is_taken(tmp_path: Path) -> None:
    (tmp_path / "Ideas.md").write_text("mine")
    with pytest.raises(FileExistsError):
        create_exactly(tmp_path / "Ideas.md", b"theirs")
    assert (tmp_path / "Ideas.md").read_text() == "mine" and sorted(p.name for p in tmp_path.iterdir()) == ["Ideas.md"]
    assert create_exactly(tmp_path / "a" / "b.md", b"new").read_bytes() == b"new"


def test_putting_back_a_cut_off_run_keeps_what_was_written_since(vault: Path, tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    apply.prepare(vault, steps(), runs / "1", STARTED)
    apply.perform(vault, steps()[0])  # the run got as far as its first append, then the power went
    with (vault / "Reading.md").open("ab") as page:
        page.write(b"- captured by the bot after the crash\n")
    assert "was cut off, so it was put back" in apply.recover(vault, runs)
    assert (vault / "Reading.md").read_bytes() == "# Reading\n\n- old — café\r\n".encode() + \
        b"- captured by the bot after the crash\n"


def test_a_page_something_else_made_during_the_run_is_left_alone(vault: Path, tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    perform = apply.perform

    def capture_first(root: Path, step: Step) -> None:
        if step.kind == "create":  # a prefix capture makes the page a moment before the run does
            (root / "Topics/Deep").mkdir(parents=True, exist_ok=True)
            (root / "Topics/Deep/Focus.md").write_bytes(b"- the capture's idea\n")
        perform(root, step)

    monkeypatch.setattr(apply, "perform", capture_first)
    with pytest.raises(ApplyError):
        apply.apply(vault, steps(), tmp_path / "runs" / "1", STARTED)
    assert (vault / "Topics/Deep/Focus.md").read_bytes() == b"- the capture's idea\n"
    assert (vault / "Reading.md").read_bytes() == "# Reading\n\n- old — café\r\n".encode()


def test_a_page_changed_some_other_way_is_left_as_it_is_and_said(vault: Path, tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    apply.prepare(vault, steps(), runs / "1", STARTED)
    apply.perform(vault, steps()[0])
    (vault / "Reading.md").write_bytes(b"# Reading, rewritten by hand\n")
    assert "Reading.md: changed since" in apply.recover(vault, runs)
    assert (vault / "Reading.md").read_bytes() == b"# Reading, rewritten by hand\n"


@pytest.mark.parametrize("damage", [
    lambda copy: copy.write_bytes(b""),  # the power went before the copy reached the disk
    lambda copy: copy.write_bytes(copy.read_bytes()[:-1] + b"?"),  # same length, other bytes
    lambda copy: copy.unlink(),
])
def test_a_copy_that_isnt_whole_is_never_put_back(vault: Path, tmp_path: Path, damage: object) -> None:
    runs = tmp_path / "runs"
    run = runs / "20261130-030000-000000"
    apply.apply(vault, [Step("append", "Reading.md", b"- new\n")], run, STARTED)
    manifest = json.loads((run / apply.MANIFEST).read_text())
    (run / apply.MANIFEST).write_text(json.dumps({**manifest, "state": apply.APPLYING}))  # as if cut off
    damage(run / "0000")  # type: ignore[operator]
    page = (vault / "Reading.md").read_bytes()
    said = apply.recover(vault, runs)
    assert "putting it back failed for Reading.md" in said and (vault / "Reading.md").read_bytes() == page
    assert apply.load(run).state == apply.ROLLED_BACK


def test_undo_never_puts_back_a_copy_that_isnt_whole(vault: Path, tmp_path: Path) -> None:
    run = tmp_path / "runs" / "1"
    apply.apply(vault, [Step("append", "Reading.md", b"- new\n")], run, STARTED)
    (run / "0000").write_bytes(b"")
    page = (vault / "Reading.md").read_bytes()
    with pytest.raises(ApplyError, match="Reading.md: its copy from before the run isn't the one Engram made"):
        apply.undo(vault, run)
    assert (vault / "Reading.md").read_bytes() == page and apply.load(run).state == apply.APPLIED


def test_the_copies_and_the_manifest_are_on_disk_before_the_first_change(vault: Path, tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    run = tmp_path / "runs" / "1"
    events: list[str] = []
    real_synced, real_perform = apply.synced, apply.perform

    def synced(path: Path) -> None:
        events.append(f"synced {path.relative_to(tmp_path).as_posix()}")
        real_synced(path)

    def perform(root: Path, step: Step) -> None:
        events.append("changed the vault")
        real_perform(root, step)

    monkeypatch.setattr(apply, "synced", synced)
    monkeypatch.setattr(apply, "perform", perform)
    apply.apply(vault, steps(), run, STARTED)
    first = events.index("changed the vault")
    assert {"synced runs/1/0000", "synced runs/1/0002", "synced runs/1/0003", "synced runs/1/.manifest.json.tmp",
            "synced runs/1", "synced runs"} <= set(events[:first])


def test_syncing_falls_back_to_fsync_where_the_full_kind_is_missing(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "copy").write_bytes(b"x")
    fsynced: list[int] = []
    real_fsync = os.fsync

    def fsync(descriptor: int) -> None:
        fsynced.append(descriptor)
        real_fsync(descriptor)

    def unsupported(descriptor: int, command: int) -> int:
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(os, "fsync", fsync)
    apply.synced(tmp_path / "copy")  # the real call for this system, on a file and on a folder
    apply.synced(tmp_path)
    monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(fcntl, "fcntl", unsupported)
    fsynced.clear()
    apply.synced(tmp_path / "copy")
    assert len(fsynced) == 1


@pytest.mark.parametrize("damaged", [b"", b"{not json", b"[]", b'{"started": "x"}', b'{"started": "x", "state": '
                                     b'"applied", "records": [1], "folders": []}', b"\xff\xfe"])
def test_a_run_whose_manifest_cant_be_read_is_skipped_and_named(vault: Path, tmp_path: Path, damaged: bytes) -> None:
    before = tree(vault)
    runs = tmp_path / "runs"
    (runs / "20261129-030000-000000").mkdir(parents=True)
    (runs / "20261129-030000-000000" / apply.MANIFEST).write_bytes(damaged)
    apply.prepare(vault, steps(), runs / "20261130-030000-000000", STARTED)
    apply.perform(vault, steps()[0])  # a later run, cut off: still put back
    said = apply.recover(vault, runs)
    assert said.startswith(f"the filing run in {runs / '20261129-030000-000000'} was skipped: ")
    assert f"move it out of {runs} to stop this message" in said and "was cut off, so it was put back" in said
    assert tree(vault) == before
    with pytest.raises(ApplyError, match="manifest.json can't be read"):
        apply.load(runs / "20261129-030000-000000")
    assert (runs / "20261129-030000-000000" / apply.MANIFEST).read_bytes() == damaged  # left as it is
