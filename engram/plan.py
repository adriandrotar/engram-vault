"""The filing plan: what a model may propose, and every check it must pass before Engram applies any of it.

The model never touches files. It answers with a plan in this shape (version 1), one entry per inbox note:

    {"version": 1, "notes": [
      {"note": "inbox/2026-11-30 081402 deep-work.md", "actions": [
        {"op": "append", "page": "Reading.md", "heading": "To read", "text": "- Deep Work, on focus",
         "target": "", "reason": "an article to read later"},
        {"op": "link", "page": "Projects/Focus.md", "heading": "", "text": "background reading",
         "target": "inbox/2026-11-30 081402 deep-work.md", "reason": ""}]},
      {"note": "inbox/2026-11-30 090000 call-mum.md", "actions": [
        {"op": "keep", "page": "", "heading": "", "text": "", "target": "", "reason": "no page fits this yet"}]}]}

Four operations, and nothing else:

- `append`: add `text` at the end of a page that exists (or that this plan creates first). With a `heading`, the text
  goes under it: the page's last heading, or a new one started at the end. Engram only ever adds at the end of a
  page, so a heading further up the page can't be used.
- `create`: a new page with `text`, where nothing exists yet. Folders are made as needed.
- `link`: add a line linking `target` (a file in the vault, a page this plan creates, or one of the notes being
  filed, which then links to where that note is filed) to the end of `page`, in the vault's link style; `text` is an
  optional label before the link.
- `keep`: leave the note in the inbox, saying why. It is then the note's only action.

Every action has all six fields (empty where unused), so one strict schema works with structured output on every
service. The plan is treated as hostile: unknown or repeated fields, an unknown version or operation, a path that is
absolute, climbs out with "..", is hidden, goes through a symbolic link, isn't Markdown, or points into Engram's own
folders (the inbox, the sources and attachments, `engram/`) are all refused, and so are a page or folder spelled
another way than the vault (or the plan itself) spells it (`reading.md` for `Reading.md`), text that would start with
frontmatter, anything too long, and any inbox note left out or planned twice. A plan is applied whole or not at all.

Nothing a plan writes may make the vault reach the web on its own: an image embedded from a web address, or HTML that
loads something, is refused (Obsidian fetches those whenever the page is shown, so a hostile capture could have the
model put the vault map into one's address). Any other web address must be copied word for word from the note being
filed, or from what was saved with it.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from engram.rules import clean

VERSION = 1
OPS = ("append", "create", "link", "keep")
FIELDS = ("op", "page", "heading", "text", "target", "reason")
PLAN_CHARS = 200_000  # the most of a model's answer that is read at all
TEXT_CHARS = 4000  # what one action may add to a page
LABEL_CHARS, HEADING_CHARS, REASON_CHARS = 200, 120, 300
PATH_CHARS, NAME_CHARS = 240, 120
MAX_ACTIONS = 10  # for one note
PAGE_READ_BYTES = 4 * 1024 * 1024  # a page bigger than this isn't read for its headings
HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t#]*$")
FENCE = re.compile(r"^\s*(```|~~~)")
ERRORS_SHOWN = 20
SCHEME = r"[A-Za-z][A-Za-z0-9+.-]*:"
# An image embedded from the web: ![alt](https://…), ![alt](<//…>), ![[https://…]].
REMOTE_IMAGE = re.compile(rf"!\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*<?\s*(?:{SCHEME}|//)|!\[\[\s*(?:{SCHEME}|//)")
# HTML that loads something when shown: one of these tags, or any tag with an attribute that names something to fetch.
LOADING_TAG = re.compile(r"<\s*(?:img|image|picture|source|audio|video|track|iframe|frame|frameset|object|embed|"
                         r"applet|link|script|style|svg|base|meta)\b", re.I)
TAG = re.compile(r"<[A-Za-z][^>]*")
LOADING_ATTRIBUTE = re.compile(r"\s(?:src|srcset|lowsrc|background|poster|style|data|formaction|xlink:href)\s*=",
                               re.I)
WEB_ADDRESS = re.compile(rf"(?:{SCHEME})?//[^\s<>\"'`\\]+|\bwww\.[^\s<>\"'`\\]+", re.I)
ANGLED = re.compile(r"\]\(\s*<([^>\n]*)>")  # [label](<address with spaces>): the whole address counts
TRAILING = ".,;:!?)]}*_~"  # Markdown or a sentence around an address, not part of it

# The schema the services are asked to follow. Engram checks every answer itself as well: a schema is a request, not
# a guarantee (and small local models break it).
SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "version": {"type": "integer", "enum": [VERSION]},
        "notes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "note": {"type": "string"},
                    "actions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "op": {"type": "string", "enum": list(OPS)},
                                **{name: {"type": "string"} for name in FIELDS[1:]},
                            },
                            "required": list(FIELDS),
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["note", "actions"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["version", "notes"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Action:
    op: str
    page: str = ""
    heading: str = ""
    text: str = ""
    target: str = ""
    reason: str = ""


@dataclass(frozen=True)
class NotePlan:
    note: str  # the inbox note, inside the vault: "inbox/2026-11-30 081402 deep-work.md"
    actions: tuple[Action, ...]

    @property
    def kept(self) -> bool:
        return self.actions[0].op == "keep"


@dataclass(frozen=True)
class Plan:
    notes: tuple[NotePlan, ...]


@dataclass(frozen=True)
class Ground:
    """What a plan is checked against: the vault, the notes in this run, and the folders that are Engram's."""
    root: Path  # the vault, resolved
    notes: tuple[str, ...]  # the inbox notes in this run, inside the vault
    protected: tuple[str, ...]  # folders inside the vault no plan may write in
    # each note's own text and what was saved with it: a web address in its actions must be copied from there
    said: Mapping[str, str] = field(default_factory=dict)


@dataclass
class PageState:
    """A page as it will be by this point in the plan."""
    exists: bool
    last: str | None = None  # its last heading, folded
    headings: set[str] = field(default_factory=set)


class DuplicateError(ValueError):
    pass


def folded(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def flat(text: str) -> str:
    return " ".join(text.split())


def headings_of(text: str) -> list[str]:
    """The Markdown headings in a page, in order, outside code blocks and frontmatter."""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":  # frontmatter: skip to its closing line
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() in ("---", "...")), 0)
        lines = lines[end + 1:]
    found: list[str] = []
    fenced = False
    for line in lines:
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced and (match := HEADING.match(line)):
            found.append(flat(match.group(1)))
    return found


def no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise DuplicateError(f"the field {repeated[0]!r} appears twice in one object")
    return dict(pairs)


def decode(answer: str) -> tuple[object, list[str]]:
    """The JSON in a model's answer. A code fence or a sentence around it is tolerated (small models add them);
    anything else about it is checked strictly afterwards."""
    if len(answer) > PLAN_CHARS:
        return None, [f"the answer is {len(answer):,} characters; a plan may be at most {PLAN_CHARS:,}"]
    text = answer.strip()
    candidates = [text]
    if "{" in text and "}" in text:
        candidates.append(text[text.index("{"):text.rindex("}") + 1])
    problem = "the answer isn't JSON"
    for candidate in candidates:
        try:
            return json.loads(candidate, object_pairs_hook=no_duplicates), []
        except DuplicateError as error:
            return None, [str(error)]
        except (ValueError, RecursionError) as error:
            problem = f"the answer isn't valid JSON ({error})"[:300]
    return None, [problem]


def single_line(value: str) -> bool:
    return not any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in value)


def path_problem(value: str) -> str:
    """Why `value` isn't a plain relative path inside the vault, or "" when it is."""
    if not value:
        return "is empty"
    if len(value) > PATH_CHARS:
        return f"is longer than {PATH_CHARS} characters"
    if not single_line(value):
        return "has a control character or line break in it"
    if "\\" in value or value.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", value):
        return "must be a path inside the vault, written with / and not starting with / or ~"
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "must be a plain path inside the vault, without . or .. or //"
    if any(part.startswith(".") for part in parts):
        return "is hidden (a name starting with .); Engram never writes there"
    if any(part != part.strip() for part in parts):
        return "has a name starting or ending with a space"
    if any(len(part) > NAME_CHARS for part in parts):
        return f"has a name longer than {NAME_CHARS} characters"
    return ""


def inside(path: str, folder: str) -> bool:
    return folded(path).startswith(folded(folder.rstrip("/")) + "/")


def disk_problem(root: Path, path: str) -> str:
    """Why writing at `path` would leave the vault or can't work on disk, or "" when it's fine: no symbolic link
    anywhere along it, and no file where a folder should be."""
    current = root
    parts = path.split("/")
    for index, part in enumerate(parts):
        current = current / part
        if current.is_symlink():
            return f"goes through a symbolic link ({'/'.join(parts[:index + 1])}); Engram never follows one"
        if index < len(parts) - 1 and current.exists() and not current.is_dir():
            return f"needs {'/'.join(parts[:index + 1])} to be a folder, but it's a file"
    if not os.path.realpath(current).startswith(os.path.realpath(root) + os.sep):
        return "isn't inside the vault"
    return ""


def disk_spelling(root: Path, path: str) -> str:
    """`path` as the vault spells it: each part that is there under another case of its name takes the name on disk
    (one only another Unicode form of it, as a Mac may store it, counts as the same); the rest stays as given."""
    current, spelled = root, []
    for part in path.split("/"):
        try:
            names = os.listdir(current)
        except OSError:  # not a folder, or not there yet: the rest is new
            names = []
        found = part if part in names else next((name for name in names if folded(name) == folded(part)), part)
        if unicodedata.normalize("NFC", found) == unicodedata.normalize("NFC", part):
            found = part
        spelled.append(found)
        current = current / found
    return "/".join(spelled)


def spelling_problem(page: str, spellings: dict[str, str], root: Path) -> str:
    """Why `page` spells a page or folder differently from the vault, or from this plan before it (Reading.md and
    reading.md): on a Mac both are one file, so a run and its undo would lose track of what changed; "" when not."""
    on_disk = disk_spelling(root, page)
    if on_disk != page:
        return f"{page} is spelled {on_disk} in the vault; use that spelling"
    parts = page.split("/")
    for end in range(1, len(parts) + 1):
        given = "/".join(parts[:end])
        first = spellings.setdefault(folded(given), given)
        if first != given:
            what = "page" if end == len(parts) else "folder"
            return f"{given} and {first} are the same {what} spelled two ways; use {first} every time"
    return ""


def page_problem(path: str, ground: Ground) -> str:
    problem = path_problem(path)
    if problem:
        return problem
    if not path.lower().endswith(".md") or path.split("/")[-1].lower() == ".md":
        return "isn't a Markdown page (.md)"
    mine = next((folder for folder in ground.protected if inside(path, folder)), None)
    if mine is not None:
        return f"is in {mine}/, which is Engram's own folder: no plan writes there"
    return disk_problem(ground.root, path)


def text_problem(text: str, required: bool) -> str:
    if required and not text.strip():
        return "has no text"
    if len(text) > TEXT_CHARS:
        return f"text is {len(text):,} characters; one action may add at most {TEXT_CHARS:,}"
    first = next((line for line in clean(text).splitlines() if line.strip()), "")  # as it will be written
    if first.strip() == "---":
        return "text starts with a --- line, which would be frontmatter; Engram never writes frontmatter"
    return ""


def web_problem(value: str, said: str) -> str:
    """Why `value` could make the vault reach the web by itself, or carry a web address the note didn't have; ""
    when it can't. `said` is the note's own text and what was saved with it."""
    if REMOTE_IMAGE.search(value):
        return ("has an image from the web (![…](https://…)), which would be fetched whenever the page is shown; "
                "Engram never adds one: link to it as [label](address) instead, or leave it out")
    if LOADING_TAG.search(value) or any(LOADING_ATTRIBUTE.search(tag) for tag in TAG.findall(value)):
        return ("has HTML that loads something when shown (an <img>, <iframe>, <script>, a style or src…); Engram "
                "never adds HTML like that: write plain Markdown")
    for address in [*WEB_ADDRESS.findall(value), *filter(WEB_ADDRESS.search, ANGLED.findall(value))]:
        if address not in said and address.rstrip(TRAILING) not in said:
            shown = address if len(address) <= 80 else address[:79] + "…"
            return (f"has a web address that isn't in the note or what was saved with it ({shown}); copy web "
                    "addresses exactly as the note has them, or leave them out")
    return ""


def heading_text(heading: str) -> str:
    return flat(heading.strip().lstrip("#"))


def heading_problem(heading: str) -> str:
    if not single_line(heading):
        return "heading must be one line"
    if len(heading) > HEADING_CHARS:
        return f"heading is longer than {HEADING_CHARS} characters"
    return ""


def shape(data: object) -> tuple[Plan | None, list[str]]:
    """The plan's structure, strictly: known fields only, all present, of the right types, within the limits."""
    if not isinstance(data, dict):
        return None, ["the plan must be a JSON object with version and notes"]
    errors: list[str] = []
    unknown = sorted(set(data) - {"version", "notes"})
    if unknown:
        errors.append(f"the plan has fields Engram doesn't know: {', '.join(unknown)}")
    version = data.get("version")
    if version != VERSION or isinstance(version, bool):
        errors.append(f"version must be {VERSION} (got {version!r})")
    notes = data.get("notes")
    if not isinstance(notes, list):
        return None, [*errors, "notes must be a list, one entry per inbox note"]
    planned: list[NotePlan] = []
    for number, entry in enumerate(notes, 1):
        where = f"notes[{number}]"
        if not isinstance(entry, dict) or set(entry) != {"note", "actions"}:
            errors.append(f"{where} must have exactly the fields note and actions")
            continue
        note, actions = entry["note"], entry["actions"]
        if not isinstance(note, str) or not isinstance(actions, list):
            errors.append(f"{where}: note must be text and actions a list")
            continue
        where = f"{note[:80]!r}"
        if not 1 <= len(actions) <= MAX_ACTIONS:
            errors.append(f"{where} must have between 1 and {MAX_ACTIONS} actions (got {len(actions)})")
            continue
        parsed: list[Action] = []
        for index, action in enumerate(actions, 1):
            if not isinstance(action, dict) or set(action) != set(FIELDS):
                errors.append(f"{where}, action {index} must have exactly the fields {', '.join(FIELDS)}")
                continue
            if not all(isinstance(action[name], str) for name in FIELDS):
                errors.append(f"{where}, action {index}: every field must be text (empty when unused)")
                continue
            if action["op"] not in OPS:
                errors.append(f"{where}, action {index}: op must be one of {', '.join(OPS)} (got {action['op']!r})")
                continue
            parsed.append(Action(**{name: str(action[name]) for name in FIELDS}))
        if len(parsed) == len(actions):
            planned.append(NotePlan(note, tuple(parsed)))
    return (Plan(tuple(planned)) if not errors else None), errors


def page_state(states: dict[str, PageState], ground: Ground, page: str) -> PageState:
    key = folded(page)
    if key not in states:
        path = ground.root / page
        if path.is_file():
            with path.open("rb") as handle:
                text = handle.read(PAGE_READ_BYTES).decode("utf-8", errors="replace")
            found = headings_of(text)
            states[key] = PageState(True, folded(found[-1]) if found else None, {folded(h) for h in found})
        else:
            states[key] = PageState(path.exists())  # a folder or something odd "exists" but isn't a page
    return states[key]


def adds(state: PageState, text: str) -> None:
    """What text added at the end of a page does to its headings."""
    for heading in headings_of(text):
        state.headings.add(folded(heading))
        state.last = folded(heading)


def section(state: PageState, heading: str, page: str) -> tuple[str, bool]:
    """Whether text can go under `heading` by adding at the end of `page` (a problem, or ""), and whether that
    starts a new section there. The page's state is updated when it does."""
    wanted = heading_text(heading)
    if not wanted or state.last == folded(wanted):
        return "", False
    if folded(wanted) in state.headings:
        return (f'"{wanted}" isn\'t the last section of {page}. Engram only adds at the end of a page: use its last '
                "heading, a new heading, or none"), False
    adds(state, f"## {wanted}")
    return "", True


def check_action(action: Action, note: str, states: dict[str, PageState], spellings: dict[str, str], ground: Ground,
                 kept: frozenset[str] = frozenset()) -> str:
    """Why this action can't be applied at this point of the plan, or "" when it can."""
    unused = {"append": ("target",), "create": ("heading", "target"), "link": (),
              "keep": ()}[action.op]  # keep only reads its reason: small models often fill the rest; it's ignored
    filled = [name for name in unused if getattr(action, name)]
    if filled:
        return f"{action.op} doesn't use {', '.join(filled)}; leave {'it' if len(filled) == 1 else 'them'} empty"
    if len(action.reason) > REASON_CHARS or not single_line(action.reason):
        return f"reason must be one line of at most {REASON_CHARS} characters"
    for name in ("reason",) if action.op == "keep" else ("heading", "text", "reason"):  # all that's written down
        problem = web_problem(getattr(action, name), ground.said.get(note, ""))
        if problem:
            return f"{name} {problem}"
    if action.op == "keep":
        return "" if action.reason.strip() else "keep needs a reason, so the review list can say why"
    problem = page_problem(action.page, ground)
    if problem:
        return f"the page {action.page!r} {problem}"
    problem = spelling_problem(action.page, spellings, ground.root)
    if problem:
        return problem
    state = page_state(states, ground, action.page)
    if action.op == "create":
        if state.exists or (ground.root / action.page).exists():
            return f"{action.page} already exists; create only makes new pages (append adds to one)"
        problem = text_problem(action.text, required=True)
        if problem:
            return problem
        state.exists = True
        adds(state, clean(action.text))
        return ""
    if (ground.root / action.page).exists() and not (ground.root / action.page).is_file():
        return f"{action.page} isn't a page"
    if not state.exists:
        return f"{action.page} doesn't exist; create it first, or {action.op} to a page that's there"
    problem = heading_problem(action.heading) or (
        text_problem(action.text, required=True) if action.op == "append" else "")
    if problem:
        return problem
    if action.op == "link":
        problem = target_problem(action.target, note, states, ground, kept)
        if problem:
            return problem
        if len(action.text) > LABEL_CHARS or not single_line(action.text):
            return f"a link's text is its label: one line of at most {LABEL_CHARS} characters"
    problem, _ = section(state, action.heading, action.page)
    if problem:
        return problem
    if action.op == "append":
        adds(state, clean(action.text))
    return ""


def target_problem(target: str, note: str, states: dict[str, PageState], ground: Ground,
                   kept: frozenset[str] = frozenset()) -> str:
    problem = path_problem(target)
    if problem:
        return f"the link target {target!r} {problem}"
    if target in kept:
        return (f"the link target {target!r} stays in the inbox this run, so the link would break when it's "
                "filed later; link it once it's filed")
    if target in ground.notes:
        return ""
    created = states.get(folded(target))
    if created is not None and created.exists:
        return ""
    if disk_problem(ground.root, target) or not (ground.root / target).is_file():
        return (f"the link target {target!r} isn't a file in the vault (link to a page, a saved source, or one of "
                "the notes being filed)")
    return ""


def check(plan: Plan, ground: Ground) -> list[str]:
    """Everything wrong with applying `plan` to the vault, in order; empty when it can be applied whole."""
    errors: list[str] = []
    names = [entry.note for entry in plan.notes]
    for name in sorted({name for name in names if names.count(name) > 1}):
        errors.append(f"{name!r} is planned twice; give each inbox note exactly one entry")
    for name in [name for name in dict.fromkeys(names) if name not in ground.notes]:
        errors.append(f"{name[:120]!r} isn't one of the inbox notes to file")
    for name in [name for name in ground.notes if name not in names]:
        errors.append(f"{name!r} is missing; every inbox note needs an entry (keep it if unsure)")
    states: dict[str, PageState] = {}
    spellings: dict[str, str] = {}  # each page and folder the plan names, folded, as it first spells it
    kept = frozenset(entry.note for entry in plan.notes if entry.actions and entry.kept)
    for entry in plan.notes:
        if entry.note not in ground.notes:
            continue
        if any(action.op == "keep" for action in entry.actions) and len(entry.actions) > 1:
            errors.append(f"{entry.note!r}: keep must be the note's only action")
            continue
        for index, action in enumerate(entry.actions, 1):
            problem = check_action(action, entry.note, states, spellings, ground, kept)
            if problem:
                errors.append(f"{entry.note!r}, action {index} ({action.op}): {problem}")
    return errors


def validate(answer: str, ground: Ground) -> tuple[Plan | None, list[str]]:
    """A model's answer as a plan that can be applied whole, or the reasons it can't (for the model to put right)."""
    data, errors = decode(answer)
    if errors:
        return None, errors
    plan, errors = shape(data)
    if plan is None:
        return None, errors
    errors = check(plan, ground)
    return (plan, []) if not errors else (None, errors)
