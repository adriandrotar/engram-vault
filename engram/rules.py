"""Level 1 filing: a message that starts with a prefix you chose ("todo:", "idea:", "journal:") goes straight to the
page you named for it, as one line, instead of becoming a note in the inbox.

Typed prefixes need their colon, in any case and with stray spaces ("Todo:", "TODO :"). Spoken ones are taken as
Whisper writes them, with a pause after the word: "To do, buy milk.", "Idea. A heatmap…", "Journal: calm day".
The start of a message is compared the way the config's prefixes are stored (composed Unicode, lower case), so a
prefix in any alphabet matches as it's typed: "Straße:", "İdea:", "नोट:".

Each prefix has a style: a task (`- [ ] buy milk`), a bullet (`- a heatmap of deaths`) or an entry (the time, then
the text, kept in paragraphs: for a journal).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime

from engram.config import Rule, normalized

# Invisible characters a pasted message can start with: zero-width spaces and joiners, a byte-order mark.
INVISIBLE = "\u200b-\u200f\u2060\ufeff"
LEAD = re.compile(rf"[\s{INVISIBLE}]*")
TYPED_END = re.compile(r"\s*[:：]\s*")  # a colon, or the full-width one from Chinese and Japanese keyboards
SPOKEN_END = re.compile(r"\s*(?:[,.:;!…]|[-–—])+\s*")  # the pause Whisper writes after a spoken word
SPLIT = re.compile(r"[\s_-]+")  # how Whisper may split a spoken word: "to do", "to-do"


@dataclass(frozen=True)
class Match:
    rule: Rule
    rest: str  # the words after the prefix


def label(rule: Rule) -> str:
    """How a reply names the prefix: "todo" -> "Todo"."""
    return rule.prefix[:1].upper() + rule.prefix[1:]


def prefix_end(text: str, rule: Rule, spoken: bool) -> int | None:
    """Where the words start when `text` starts with the rule's prefix and its colon (or a spoken pause); else None.

    Each possible end of the first word is normalized and compared with the prefix, so case changes that alter a
    word's length ("İ" is two characters in lower case) still line up. Spoken, spaces and hyphens inside the word
    don't count: "to do" and "to-do" are "todo"."""
    lead = LEAD.match(text)
    begin = lead.end() if lead else 0
    want = SPLIT.sub("", rule.prefix) if spoken else rule.prefix
    end_mark = SPOKEN_END if spoken else TYPED_END
    for end in range(begin + 1, min(len(text), begin + 3 * len(rule.prefix) + 2) + 1):
        head = normalized(text[begin:end])
        if (SPLIT.sub("", head) if spoken else head) == want and not text[end - 1].isspace():
            mark = end_mark.match(text, end)
            if mark:
                return mark.end()
    return None


def first(text: str, rules: tuple[Rule, ...], spoken: bool) -> Match | None:
    found = [(end, rule) for rule in rules if (end := prefix_end(text, rule, spoken)) is not None]
    if not found:
        return None
    end, rule = max(found, key=lambda pair: pair[0])  # "to do:" over "to:", should both be prefixes
    return Match(rule, text[end:].strip())


def written(text: str, rules: tuple[Rule, ...]) -> Match | None:
    """The rule a typed message (or a caption) starts with, and the words after it."""
    return first(text, rules, spoken=False)


def spoken(text: str, rules: tuple[Rule, ...]) -> Match | None:
    """The rule a transcript starts with, and the words after it, starting with a capital as a sentence would."""
    found = first(text, rules, spoken=True)
    if found is None or not found.rest:
        return found
    return Match(found.rule, found.rest[:1].upper() + found.rest[1:])


def clean(text: str) -> str:
    """Text from outside without control characters; line breaks stay, tabs become spaces."""
    return "".join(" " if c == "\t" else c for c in text.replace("\r\n", "\n")
                   if c == "\n" or unicodedata.category(c) != "Cc")


def line(rule: Rule, words: str, links: list[str], when: datetime) -> str:
    """What's added to the page: a task or a bullet on one line, or an entry with its time, keeping your lines."""
    if rule.style != "entry":
        one = " ".join([*clean(words).split(), *links])
        return f"- [ ] {one}\n" if rule.style == "task" else f"- {one}\n"
    paragraphs = ["\n".join(ln.rstrip() for ln in p.strip().splitlines())
                  for p in re.split(r"\n\s*\n", clean(words)) if p.strip()]
    if links:
        paragraphs.append(" ".join(links))
    paragraphs = paragraphs or [""]
    paragraphs[0] = f"**{when:%H:%M}** {paragraphs[0]}".rstrip()
    return "\n\n".join(paragraphs) + "\n"
