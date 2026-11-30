from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from engram import config, rules
from engram.config import STARTER_RULES, ConfigError, Rule, Settings, page_file
from engram.rules import line, spoken, written
from tests.fakes import OWNER, TOKEN

WHEN = datetime(2026, 11, 30, 7, 5, tzinfo=timezone(timedelta(hours=1)))
TODO, IDEA, JOURNAL = STARTER_RULES


@pytest.mark.parametrize(("typed", "rule", "rest"), [
    ("todo: buy milk", TODO, "buy milk"),
    ("Todo: buy milk", TODO, "buy milk"),
    ("TODO : buy milk", TODO, "buy milk"),
    ("  todo:buy milk  ", TODO, "buy milk"),
    ("\ufeff\u200bIDEA:   a heatmap", IDEA, "a heatmap"),  # pasted with invisible characters in front
    ("journal：calm day", JOURNAL, "calm day"),  # a full-width colon
    ("Journal: line one\nline two", JOURNAL, "line one\nline two"),
])
def test_typed_prefixes_are_found_in_any_case(typed: str, rule: Rule, rest: str) -> None:
    assert written(typed, STARTER_RULES) == rules.Match(rule, rest)


@pytest.mark.parametrize("typed", [
    "todo list for later",  # no colon
    "todos: more than one",  # another word
    "my todo: not at the start",
    "to do: typed with a space",  # spaces in a word are only taken from speech
    "",
])
def test_other_text_has_no_prefix(typed: str) -> None:
    assert written(typed, STARTER_RULES) is None


@pytest.mark.parametrize(("heard", "rule", "rest"), [
    ("To do, buy milk and bread.", TODO, "Buy milk and bread."),
    ("To-do: call the bank tomorrow.", TODO, "Call the bank tomorrow."),
    ("Todo. Pack the camera.", TODO, "Pack the camera."),
    ("Idea. A heat map of where I die most.", IDEA, "A heat map of where I die most."),
    ("Idea... maybe a weekly review.", IDEA, "Maybe a weekly review."),
    ("Journal - today was calm, I slept well.", JOURNAL, "Today was calm, I slept well."),
    ("Journal: the gym was empty.", JOURNAL, "The gym was empty."),
    (" Journal, Montag war ruhig.", JOURNAL, "Montag war ruhig."),
])
def test_spoken_prefixes_are_found_as_whisper_writes_them(heard: str, rule: Rule, rest: str) -> None:
    assert spoken(heard, STARTER_RULES) == rules.Match(rule, rest)


@pytest.mark.parametrize("heard", [
    "To do list for the week is long.",  # "to do" without a pause is just words
    "I have an idea for later.",
    "Ideas are cheap, execution isn't.",
    "Journalists asked about it.",
])
def test_ordinary_speech_has_no_prefix(heard: str) -> None:
    assert spoken(heard, STARTER_RULES) is None


def test_the_longest_prefix_wins_and_odd_words_are_literal() -> None:
    own = (Rule("to", "To", "bullet"), Rule("todo", "Tasks", "task"), Rule("c++", "Code", "bullet"))
    assert written("todo: x", own) == rules.Match(own[1], "x")
    assert written("to: x", own) == rules.Match(own[0], "x")
    assert spoken("To do, x", own) == rules.Match(own[1], "X")
    assert written("c++: templates", own) == rules.Match(own[2], "templates")
    assert written("cc: x", own) is None  # "+" is not a pattern


def test_tasks_and_bullets_are_one_line_whatever_was_sent() -> None:
    assert line(TODO, "buy milk", [], WHEN) == "- [ ] buy milk\n"
    assert line(IDEA, "a\nmulti-line\r\n\tidea", ["[[x.md]]"], WHEN) == "- a multi-line idea [[x.md]]\n"
    assert line(TODO, "beep\x07 \x1b[31mred\x00", [], WHEN) == "- [ ] beep [31mred\n"  # no control characters


def test_entries_carry_the_time_and_keep_paragraphs() -> None:
    assert line(JOURNAL, "Calm day.", [], WHEN) == "**07:05** Calm day.\n"
    assert line(JOURNAL, "One.\nStill one.\n\n\nTwo.", ["[[rec.oga]]"], WHEN) == (
        "**07:05** One.\nStill one.\n\nTwo.\n\n[[rec.oga]]\n")
    assert line(JOURNAL, "", [], WHEN) == "**07:05**\n"


def test_pages_get_md_and_their_date() -> None:
    day = date(2026, 11, 30)
    assert page_file("Tasks", day) == "Tasks.md" and page_file("Notes/Ideas.MD", day) == "Notes/Ideas.MD"
    assert page_file("Journal/{date}", day) == "Journal/2026-11-30.md"
    assert page_file("Log/{year}/{year}-{month}", day) == "Log/2026/2026-11.md"


def config_with(tmp_path: Path, prefixes: str) -> Settings:
    (tmp_path / "config.toml").write_text(f'owner = 5\nvault = "/v"\n[prefixes]\n{prefixes}\n')
    return config.load(tmp_path)


@pytest.mark.parametrize(("prefixes", "complaint"), [
    ('todo = { page = "/etc/passwd", style = "task" }', "isn't inside the vault"),
    ('todo = { page = "../outside", style = "task" }', "isn't inside the vault"),
    ('todo = { page = "Journal/{date}/../../x", style = "task" }', "isn't inside the vault"),
    ('todo = { page = "", style = "task" }', "isn't inside the vault"),
    ('todo = { page = "Tasks/", style = "task" }', "isn't inside the vault"),
    ('todo = { page = "Journal/{day}", style = "entry" }', "only {date}, {year} and {month}"),
    ('todo = { page = "Journal/{date:%Y}", style = "entry" }', "only {date}"),
    ('todo = { page = "Journal/{date!r}", style = "entry" }', "only {date}"),
    ('todo = { page = "Journal/{date", style = "entry" }', "stray"),
    ('todo = { page = "Tasks", style = "checkbox" }', "task, bullet, entry"),
    ('todo = { page = "Tasks" }', "task, bullet, entry"),
    ('todo = { style = "task" }', "needs a page"),
    ('todo = { page = "Tasks", style = "task", stlye = "x" }', "stlye"),
    ('todo = "Tasks"', "must name a page and a style"),
    ('"to do" = { page = "Tasks", style = "task" }', "one word"),
    ('"" = { page = "Tasks", style = "task" }', "one word"),
    ('todo = { page = "A", style = "task" }\nTODO = { page = "B", style = "task" }', "twice"),
])
def test_bad_rules_are_refused_with_a_fix(tmp_path: Path, prefixes: str, complaint: str) -> None:
    with pytest.raises(ConfigError, match=complaint):
        config_with(tmp_path, prefixes)


def test_prefixes_must_be_a_table(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('owner = 5\nvault = "/v"\nprefixes = ["todo"]\n')
    with pytest.raises(ConfigError, match="table"):
        config.load(tmp_path)


def test_rules_are_read_in_order_in_lower_case(tmp_path: Path) -> None:
    loaded = config_with(tmp_path, 'TODO = { page = "Tasks.md", style = "task" }\n'
                                   '"日記" = { page = "日記/{date}", style = "entry" }')
    assert loaded.rules == (Rule("todo", "Tasks.md", "task"), Rule("日記", "日記/{date}", "entry"))


def test_a_phase_one_config_still_loads_with_no_rules_and_no_summary(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('owner = 5\nvault = "/v"\ninbox = "Inbox"\n')
    loaded = config.load(tmp_path)
    assert loaded.rules == () and loaded.morning_summary == "off"  # no surprise messages after upgrading


def test_rules_and_the_summary_time_round_trip(tmp_path: Path) -> None:
    settings = Settings(owner=OWNER, vault=tmp_path, morning_summary="off",
                        rules=(*STARTER_RULES, Rule("日記", 'Odd "name"', "bullet")))
    config.save(tmp_path / "c", settings, TOKEN)
    text = (tmp_path / "c" / "config.toml").read_text()
    assert 'todo = { page = "Tasks", style = "task" }' in text and "[prefixes]" in text
    assert config.load(tmp_path / "c") == settings


@pytest.mark.parametrize(("value", "expected"), [("08:00", (8, 0)), ("7:30", (7, 30)), ("23:59", (23, 59)),
                                                 ("off", None), ("OFF", None)])
def test_the_summary_time_is_a_clock_time_or_off(value: str, expected: tuple[int, int] | None) -> None:
    at = config.clock_time(value)
    assert (at.hour, at.minute) == expected if at else expected is None


@pytest.mark.parametrize("value", ["8", "24:00", "08:60", "8am", "", "never"])
def test_a_bad_summary_time_is_refused(tmp_path: Path, value: str) -> None:
    (tmp_path / "config.toml").write_text(f'owner = 5\nvault = "/v"\nmorning_summary = "{value}"\n')
    with pytest.raises(ConfigError, match="morning_summary"):
        config.load(tmp_path)


@pytest.mark.parametrize(("written_as", "typed"), [
    ("Straße", "Straße: x"), ("Straße", "STRAßE: x"), ("straße", "Straße: x"),
    ("İdea", "İdea: x"), ("İdea", "i\u0307dea: x"),  # Turkish capital dotted I, two characters in lower case
    ("नोट", "नोट: x"),  # Hindi: its vowel sign is a combining mark
    ("Café", "CAFÉ: x"), ("Café", "Cafe\u0301: x"),  # é composed or as e + accent
])
def test_prefixes_in_any_alphabet_match_as_typed(tmp_path: Path, written_as: str, typed: str) -> None:
    [rule] = config_with(tmp_path, f'"{written_as}" = {{ page = "P", style = "bullet" }}').rules
    assert written(typed, (rule,)) == rules.Match(rule, "x")


def test_a_prefix_that_only_differs_from_another_word_doesnt_match(tmp_path: Path) -> None:
    [rule] = config_with(tmp_path, '"Straße" = { page = "P", style = "bullet" }').rules
    assert written("Strasse: x", (rule,)) is None and written("Straßen: x", (rule,)) is None


@pytest.mark.parametrize("word", ["-", "__", "-_-", "to do", "todo!", "a" * 31])
def test_a_prefix_needs_a_letter_or_digit_and_nothing_odd(tmp_path: Path, word: str) -> None:
    with pytest.raises(ConfigError, match="one word"):
        config_with(tmp_path, f'"{word}" = {{ page = "P", style = "task" }}')


@pytest.mark.parametrize("page", ["Tasks\\u0000", "Tasks\\nmore", "a/\\u0007b", "Ta\\u2028sks"])
def test_control_characters_in_a_page_are_refused(tmp_path: Path, page: str) -> None:
    with pytest.raises(ConfigError, match="control character"):
        config_with(tmp_path, f'todo = {{ page = "{page}", style = "task" }}')


def test_a_config_with_no_prefixes_writes_the_starters_as_examples(tmp_path: Path) -> None:
    config.save(tmp_path, Settings(owner=OWNER, vault=tmp_path), TOKEN)
    text = (tmp_path / "config.toml").read_text()
    assert '# todo = { page = "Tasks", style = "task" }' in text and config.load(tmp_path).rules == ()
    assert config.declares_prefixes(tmp_path) and not config.declares_prefixes(tmp_path / "nowhere")
