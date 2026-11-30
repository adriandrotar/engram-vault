"""Applying a filing run to the vault: snapshot first, then write, and on any failure put everything back.

A run is a list of steps, each already checked and rendered: add bytes at the end of a page, create a page that
doesn't exist, or move an inbox note to where filed notes go. Before anything is written, every file a step will
change or remove is copied into the run's folder in Engram's cache, and every file and folder it will create is
noted, in a manifest written before the first change. Then the steps run in order. If one fails, every changed file
gets its old bytes back, every created file and folder is removed, and moved notes return to the inbox, so the vault
is as it was, byte for byte, except for anything written to those files meanwhile (a capture's line), which stays; a
file changed in some other way is left as it is and named. A run that was cut off (the computer lost power mid-run)
is found by its manifest and put back the same way before the next one starts. The copies and the manifest are on
the disk itself before the first change, and each copy is checked against the fingerprint taken with it before it
is put back: one that doesn't match (a power cut while it was written) is never put back, and its file is named.

After a run, the manifest also holds a fingerprint (SHA-256) of each file as the run left it. `engram undo` puts
the last run back only if none of those files has changed since, so it never throws away an edit of yours. (The
review page is left out of that: ticking its lines is what it's for. Undo adds a line to it instead.)
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

from engram.vault import append_to, create_exactly, gap

MANIFEST = "manifest.json"
KEEP_RUNS = 10  # the most recent runs whose snapshots are kept
APPLYING, APPLIED, ROLLED_BACK, UNDONE = "applying", "applied", "rolled back", "undone"


class ApplyError(Exception):
    """A run couldn't be applied (and was put back), or couldn't be undone; the message says why."""


@dataclass(frozen=True)
class Step:
    """One change to the vault, ready to make."""
    kind: str  # "append" (to the end of a page, creating it if it isn't there), "create", or "move"
    path: str  # inside the vault: the page written, or where a moved note goes
    data: bytes  # what's added, the new page, or the moved note
    paragraph: bool = False  # append: a blank line before it, as for a new section
    source: str = ""  # move: the inbox note that goes
    undoable: bool = True  # False for the review page, which undo leaves alone


@dataclass
class Record:
    """A file a run touches: whether it was there before (and where its copy is), and how the run left it."""
    path: str
    existed: bool
    snapshot: str = ""  # the copy's name in the run folder, when it existed
    after: str = ""  # SHA-256 as the run left it; "" for a file the run removed
    undoable: bool = True
    # How the file reads after each of the run's steps on it (length, SHA-256 of that many bytes), starting from
    # how it was. Putting back keeps whatever was written after the run's part (a capture's line, an edit).
    stages: list[list[int | str]] = field(default_factory=list)


@dataclass
class Manifest:
    started: str
    state: str
    records: list[Record] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)  # created by the run, deepest last
    version: int = 1


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(path: Path) -> str:
    return digest(path.read_bytes())


def later_part(data: bytes, stages: list[list[int | str]]) -> bytes | None:
    """What was written after the run's part of a file: the bytes past the furthest stage the file still starts
    with; None when it doesn't start with any (changed in some other way)."""
    for length, sha in reversed(stages):
        if isinstance(length, int) and len(data) >= length and digest(data[:length]) == sha:
            return data[length:]
    return None


def synced(path: Path) -> None:
    """Make sure what was written to a file or folder is on the disk itself, not only in the system's cache, so a
    power cut can't lose it: F_FULLFSYNC on a Mac (where a plain fsync can stop in the drive's cache), else fsync."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        full = getattr(fcntl, "F_FULLFSYNC", None)
        if full is None:
            os.fsync(descriptor)
        else:
            try:
                fcntl.fcntl(descriptor, full)
            except OSError:  # a file system that doesn't have it (some network drives): the plain kind
                os.fsync(descriptor)
    finally:
        os.close(descriptor)


def save(run: Path, manifest: Manifest) -> None:
    temporary = run / f".{MANIFEST}.tmp"
    temporary.write_text(json.dumps(asdict(manifest), indent=1), encoding="utf-8")
    synced(temporary)
    temporary.replace(run / MANIFEST)
    synced(run)


def load(run: Path) -> Manifest:
    try:
        data = json.loads((run / MANIFEST).read_text(encoding="utf-8"))
        return Manifest(str(data["started"]), str(data["state"]), [Record(**r) for r in data["records"]],
                        [str(f) for f in data["folders"]], int(data.get("version", 1)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ApplyError(f"{run / MANIFEST} can't be read ({type(error).__name__}: {error})") from error


def missing_folders(root: Path, path: str) -> list[str]:
    """The folders above `path` that don't exist yet, outermost first."""
    parts = path.split("/")[:-1]
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1) if not (root / "/".join(parts[:i])).exists()]


def prepare(root: Path, steps: list[Step], run: Path, started: str) -> Manifest:
    """Copy every file the steps change or remove, note every file and folder they create, and write it all down
    before the first change, on the disk itself: a power cut can't leave a copy that's missing or half written."""
    run.mkdir(parents=True, exist_ok=True)
    os.chmod(run, 0o700)  # the copies are your notes
    manifest = Manifest(started, APPLYING)
    seen: dict[str, Record] = {}
    originals: dict[str, bytes] = {}

    def note(path: str, undoable: bool) -> None:
        if path in seen:
            return
        target = root / path
        record = Record(path, target.exists(), undoable=undoable)
        if record.existed:
            record.snapshot = f"{len(seen):04d}"
            originals[path] = target.read_bytes()
            (run / record.snapshot).write_bytes(originals[path])
            synced(run / record.snapshot)
            record.stages.append([len(originals[path]), digest(originals[path])])  # checked before it's put back
        seen[path] = record
        manifest.records.append(record)
        manifest.folders += [f for f in missing_folders(root, path) if f not in manifest.folders]

    for step in steps:
        if step.kind == "move":
            note(step.source, step.undoable)
        note(step.path, step.undoable)
    expected: dict[str, bytes | None] = {}
    for step in steps:
        record = seen[step.path]
        before = expected.get(step.path, originals.get(step.path))
        after = before + gap(before[-2:], step.paragraph) + step.data \
            if step.kind == "append" and before is not None else step.data
        expected[step.path] = after
        record.stages.append([len(after), digest(after)])
    save(run, manifest)
    synced(run.parent)  # the run's folder itself
    return manifest


def perform(root: Path, step: Step) -> None:
    target = root / step.path
    if step.kind == "append":
        append_to(target, step.data.decode(), step.paragraph)
    elif step.kind == "create":
        create_exactly(target, step.data)
    elif step.kind == "move":
        create_exactly(target, step.data)
        (root / step.source).unlink()
    else:
        raise ApplyError(f"unknown step {step.kind!r}")


def put_back(root: Path, run: Path, manifest: Manifest, only_undoable: bool) -> list[str]:
    """Return every recorded file to how it was before the run; the problems, if any part of that failed."""
    problems: list[str] = []
    for record in reversed(manifest.records):
        if only_undoable and not record.undoable:
            continue
        target = root / record.path
        try:
            if record.existed:
                data = (run / record.snapshot).read_bytes()
                if not record.stages or [len(data), digest(data)] != record.stages[0]:
                    problems.append(f"{record.path}: its copy from before the run isn't the one Engram made (cut "
                                    "short by a power cut?), so it was left as it is")
                    continue
                if target.exists():  # rewritten in place, so an editor holding it open keeps the same file
                    later = later_part(target.read_bytes(), record.stages)
                    if later is None:
                        problems.append(f"{record.path}: changed since in a way Engram can't separate from the run, "
                                        "so left as it is")
                        continue
                    with target.open("r+b") as handle:
                        handle.write(data + later)
                        handle.truncate()
                else:
                    create_exactly(target, data)
            elif target.exists():
                later = later_part(target.read_bytes(), record.stages)  # a new file's stages start with the run
                if later == b"" or not record.stages:
                    target.unlink()
                elif later is not None:  # the run made it and something was added since: keep only that
                    with target.open("r+b") as handle:
                        handle.write(later.lstrip(b"\n"))
                        handle.truncate()
                # else: not the run's file (made by something else meanwhile): left alone
        except OSError as error:
            problems.append(f"{record.path}: {error.strerror or error}")
    for folder in reversed(manifest.folders):
        with contextlib.suppress(OSError):  # not empty (something else is in it now) or gone: left as it is
            (root / folder).rmdir()
    return problems


def apply(root: Path, steps: list[Step], run: Path, started: str) -> Manifest:
    """Make every change, or none: on any failure the vault is put back and ApplyError says what happened."""
    manifest = prepare(root, steps, run, started)
    try:
        for step in steps:
            perform(root, step)
        for record in manifest.records:
            target = root / record.path
            record.after = fingerprint(target) if target.exists() else ""
    except Exception as error:
        problems = put_back(root, run, manifest, only_undoable=False)
        manifest.state = ROLLED_BACK
        save(run, manifest)
        cause = f"{type(error).__name__}: {error}"
        if problems:
            raise ApplyError(f"{cause}; putting the vault back also failed for {'; '.join(problems)} (the copies "
                             f"are in {run})") from error
        raise ApplyError(f"{cause}; everything was put back as it was") from error
    manifest.state = APPLIED
    save(run, manifest)
    return manifest


def runs_in(folder: Path) -> list[Path]:
    """Earlier runs, oldest first (their folders are named by when they started)."""
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_dir() and (p / MANIFEST).is_file())


def readable(folder: Path) -> tuple[list[tuple[Path, Manifest]], list[str]]:
    """Earlier runs whose manifest can be read, oldest first, and a line for each one that can't: it is skipped and
    left as it is, so one damaged run never stops filing or undo."""
    found: list[tuple[Path, Manifest]] = []
    skipped: list[str] = []
    for run in runs_in(folder):
        try:
            found.append((run, load(run)))
        except ApplyError as error:
            skipped.append(f"the filing run in {run} was skipped: {error}. Any copies of your files from it are in "
                           f"that folder; once you've looked, move it out of {folder} to stop this message")
    return found, skipped


def recover(root: Path, folder: Path) -> str:
    """Put back a run that was cut off before it finished; what was done, and any run that couldn't be read (and was
    skipped), or "" when there was neither."""
    found, said = readable(folder)
    for run, manifest in found:
        if manifest.state == APPLYING:
            problems = put_back(root, run, manifest, only_undoable=False)
            manifest.state = ROLLED_BACK
            save(run, manifest)
            said.append(f"the run of {manifest.started} was cut off, and putting it back failed for "
                        f"{'; '.join(problems)} (the copies are in {run})" if problems else
                        f"the run of {manifest.started} was cut off, so it was put back")
            break
    return "; ".join(said)


def undoable(manifest: Manifest) -> bool:
    """A run that was applied and changed something undo can put back (not one that only kept notes)."""
    return manifest.state == APPLIED and any(record.undoable for record in manifest.records)


def changed_since(root: Path, manifest: Manifest) -> list[str]:
    """Files the run touched that are no longer as it left them (so undoing it would lose something)."""
    changed: list[str] = []
    for record in manifest.records:
        if not record.undoable:
            continue
        target = root / record.path
        now = fingerprint(target) if target.is_file() else ""
        if now != record.after or (not record.after and target.exists()):
            changed.append(record.path)
    return changed


def undo(root: Path, run: Path) -> Manifest:
    """Put the vault back as it was before `run`, if nothing it touched has changed since."""
    manifest = load(run)
    if manifest.state != APPLIED:
        raise ApplyError(f"the last filing run ({manifest.started}) was {manifest.state}; there's nothing to undo")
    changed = changed_since(root, manifest)
    if changed:
        raise ApplyError("these were changed after the run, so undoing it would lose that: " + ", ".join(changed)
                         + ". Put them right by hand instead")
    problems = put_back(root, run, manifest, only_undoable=True)
    if problems:
        raise ApplyError(f"undoing failed for {'; '.join(problems)} (the copies are in {run})")
    manifest.state = UNDONE
    save(run, manifest)
    return manifest


def prune(folder: Path, keep: int = KEEP_RUNS) -> None:
    """Only the most recent runs' copies are kept."""
    for run in runs_in(folder)[:-keep]:
        shutil.rmtree(run, ignore_errors=True)
