from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from engram import summary
from engram.summary import Entry, counted, due, keep_from, last_sent, mark_sent, read, record, text, unsent

DAY = date(2026, 11, 29)
TODAY = DAY + timedelta(days=1)


def at(day: date, hour: int, minute: int = 0) -> datetime:
    """That wall-clock time here, with the offset it has on that day (not today's: summer time differs)."""
    return datetime(day.year, day.month, day.day, hour, minute).astimezone()


def test_it_is_due_once_a_day_after_its_time() -> None:
    eight = time(8, 0)
    today = date(2026, 11, 30)
    assert not due(at(today, 7, 59), eight, None)
    assert due(at(today, 8, 0), eight, None) and due(at(today, 8, 0), eight, today - timedelta(days=1))
    assert not due(at(today, 9, 0), eight, today)  # already sent today: a restart doesn't send it again
    assert due(at(today, 15, 30), eight, today - timedelta(days=3))  # off at 08:00, on later that day: still sent


def test_the_log_round_trips_and_skips_broken_lines(tmp_path: Path) -> None:
    log = tmp_path / "state" / summary.LOG_FILE
    one = Entry(at(DAY, 9, 15), "article", "Deep Work: “quotes” and\nnewlines", "", "")
    two = Entry(at(DAY, 21, 0), "file", "film.mov", "", "25.0 MB, over Telegram's 20 MB for bots", lost=True)
    record(log, one)
    with log.open("a") as broken:
        broken.write('{"when": "2026-11-29T10:00:00+00:00", "kind": "thou\n\nnot json at all\n')
    record(log, two)
    assert read(log) == [one, two] and oct(log.stat().st_mode & 0o777) == "0o600"
    assert read(tmp_path / "nothing.jsonl") == []


def test_everything_before_today_is_unsent_and_then_forgotten(tmp_path: Path) -> None:
    log = tmp_path / summary.LOG_FILE
    for entry in (Entry(at(DAY - timedelta(days=1), 23, 59), "thought", "the day before", ""),
                  Entry(at(DAY, 0, 1), "thought", "yesterday early", ""),
                  Entry(at(DAY, 23, 59), "thought", "yesterday late", "Tasks.md"),
                  Entry(at(TODAY, 6, 0), "thought", "today", "")):
        record(log, entry)
    assert [e.title for e in unsent(log, TODAY)] == ["the day before", "yesterday early", "yesterday late"]
    keep_from(log, TODAY)
    assert [e.title for e in read(log)] == ["today"]
    keep_from(tmp_path / "missing.jsonl", DAY)  # nothing to forget is fine


def test_a_gap_of_several_days_is_summarised_since_its_first_day() -> None:
    friday, monday = date(2026, 11, 27), date(2026, 11, 30)
    message = text([Entry(at(friday, 18), "thought", "friday thought", ""),
                    Entry(at(friday + timedelta(days=1), 12), "thought", "saturday, queued in Telegram", "")], monday)
    assert message.startswith("☀️ <b>Since Friday 27 November: 2 saved</b>")
    assert "friday thought" in message and "saturday, queued in Telegram" in message


def test_the_day_it_was_last_sent_is_remembered(tmp_path: Path) -> None:
    sent = tmp_path / summary.SENT_FILE
    assert last_sent(sent) is None
    mark_sent(sent, DAY)
    assert last_sent(sent) == DAY
    sent.write_text("garbage")
    assert last_sent(sent) is None


def test_kinds_are_counted_in_plain_words() -> None:
    assert counted(Counter(["thought", "thought", "voice", "youtube"])) == "2 thoughts · 1 voice note · 1 video"
    assert counted(Counter(["audio"])) == "1 audio file"


def test_the_summary_groups_by_page_and_lists_problems() -> None:
    entries = [
        Entry(at(DAY, 9), "thought", "call the bank", "Tasks.md"),
        Entry(at(DAY, 10), "article", "Deep <Work>", ""),
        Entry(at(DAY, 11), "voice", "Calm day", "Journal/2026-11-29.md"),
        Entry(at(DAY, 12), "link", "https://news.example/story", "", "couldn't read the page: the site refused (403)"),
        Entry(at(DAY, 13), "file", "film.mov", "", "25.0 MB, over Telegram's 20 MB for bots", lost=True),
    ]
    message = text(entries, TODAY)
    assert message.startswith("☀️ <b>Yesterday, Sunday 29 November: 4 saved</b>\n")
    assert "1 thought · 1 article · 1 voice note · 1 link" in message
    assert "<b>Inbox</b> (2)\n📰 Deep &lt;Work&gt;\n🔗 https://news.example/story" in message
    assert "<b>Journal/2026-11-29</b> (1)\n🎙 Calm day" in message and "<b>Tasks</b> (1)\n💭 call the bank" in message
    assert message.index("Inbox") < message.index("Journal") < message.index("Tasks")
    assert "⚠️ <b>2 with a problem</b>" in message and "✗ not saved film.mov: 25.0 MB" in message
    assert "• https://news.example/story: couldn't read the page" in message


def test_a_busy_day_cuts_titles_short_but_keeps_problems_and_pages() -> None:
    entries = [Entry(at(DAY, 9), "thought", f"thought number {i} " + "x" * 60, "") for i in range(60)]
    entries += [Entry(at(DAY, 10), "thought", f"task {i} " + "y" * 60, "Tasks.md") for i in range(60)]
    entries.append(Entry(at(DAY, 20), "voice", "voice note", "", "RuntimeError: disk full", lost=True))
    message = text(entries, TODAY)
    assert len(message) <= summary.MESSAGE_CHARS and "120 saved" in message
    assert message.index("⚠️ <b>1 with a problem</b>") < message.index("<b>Inbox</b> (60)")
    assert "✗ not saved voice note: RuntimeError: disk full" in message
    assert "<b>Tasks</b> (60)" in message and message.count("more") == 2 and message.endswith("more")


def test_more_problems_than_fit_still_leave_every_page_named() -> None:
    entries = [Entry(at(DAY, 9), "file", f"file {i}.mov", "", "x" * 200, lost=True) for i in range(80)]
    entries += [Entry(at(DAY, 10), "thought", "one task", "Tasks.md")]
    message = text(entries, TODAY)
    assert len(message) <= summary.MESSAGE_CHARS and "more problems" in message and "<b>Tasks</b> (1)" in message


def test_a_day_when_only_things_failed_still_says_so() -> None:
    message = text([Entry(at(DAY, 9), "message", "hello", "", "PermissionError: denied", lost=True)], TODAY)
    assert "0 saved" in message and "✗ not saved hello: PermissionError: denied" in message


def test_times_from_another_offset_land_on_the_right_local_day(tmp_path: Path) -> None:
    log = tmp_path / summary.LOG_FILE
    noon_local = at(DAY, 12)
    elsewhere = noon_local.astimezone(timezone(timedelta(hours=-11)))  # same moment, another clock
    record(log, Entry(elsewhere, "thought", "the same moment", ""))
    assert [e.title for e in unsent(log, TODAY)] == ["the same moment"]


def test_filing_runs_round_trip_and_read_in_a_line(tmp_path: Path) -> None:
    log = tmp_path / "state" / summary.FILED_FILE
    summary.record_filed(log, summary.Filed(at(TODAY, 3), 3, 2, 1))
    with log.open("a") as broken:
        broken.write("{half a line\n")
    summary.record_filed(log, summary.Filed(at(TODAY, 4), 1, 1, 0))
    runs = summary.read_filed(log)
    assert [r.filed for r in runs] == [2, 1] and oct(log.stat().st_mode & 0o777) == "0o600"
    assert summary.filed_lines(runs, "engram/review.md") == [
        "🗂 <b>Filed by the model:</b> 3 notes, 1 kept in the inbox. The review list is on engram/review."]
    failed = [summary.Filed(at(TODAY, 3), 2, 0, 0, "x <y>"), summary.Filed(at(TODAY, 4), 2, 0, 0, "z")]
    assert summary.filed_lines(failed, "engram/review.md") == ["⚠️ <b>Filing didn't happen</b> (2 times): z"]
    assert summary.read_filed(tmp_path / "none.jsonl") == []
