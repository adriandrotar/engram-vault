from __future__ import annotations

import io
import itertools
import stat
import sys
import termios
from collections.abc import Callable
from pathlib import Path

import pytest

from engram import config, setup
from engram.setup import Answers, Console, SetupError
from engram.telegram import Bot, TelegramError
from tests.fakes import OWNER, TOKEN, FakeBot, update

SECRET = TOKEN.split(":")[1]


def console(answers: list[str], secret: str) -> Console:
    queue = iter(answers)
    return Console(ask=lambda _q: next(queue), ask_secret=lambda _q: secret, out=io.StringIO())


def ticking() -> Callable[[], float]:
    counter = itertools.count()
    return lambda: float(next(counter))


def run(tmp_path: Path, answers: Answers, talk: Console, fake: FakeBot) -> config.Settings:
    def make_bot(token: str) -> Bot:
        assert token == TOKEN
        return fake

    return setup.run(answers, tmp_path / "config", talk, make_bot, ticking())


def test_flags_alone_set_everything_up(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    fake = FakeBot({}, [])
    talk = console([], "")
    saved = run(tmp_path, Answers(TOKEN, OWNER, str(tmp_path / "notes"), None, False), talk, fake)
    assert saved.owner == OWNER and saved.vault == (tmp_path / "notes").resolve() and saved.inbox == "inbox"
    assert (tmp_path / "notes" / "inbox").is_dir()
    assert config.load_token(tmp_path / "config") == TOKEN
    assert stat.S_IMODE((tmp_path / "config" / "token").stat().st_mode) == 0o600
    assert SECRET not in talk.out.getvalue()  # type: ignore[attr-defined]
    assert ("getMe", {}) in fake.calls


def test_the_owner_is_found_from_the_first_message(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    early = update(4, {"text": "sent before setup asked"}, sender=555)
    group = update(5, {"text": "hello all"}, chat_type="group")
    stranger = update(6, {"text": "hi"}, sender=555)
    stranger["message"]["from"]["first_name"] = "Mallory"
    mine = update(7, {"text": "hello"})
    mine["message"]["from"].update({"last_name": "Lovelace", "username": "ada"})
    fake = FakeBot({}, [[early], [group, stranger], [mine]])
    questions: list[str] = []
    replies = iter(["", "y", str(tmp_path / "notes"), "Inbox/Phone", ""])  # Enter is no; "": no AI filing

    def ask(question: str) -> str:
        questions.append(question)
        return next(replies)

    talk = Console(ask=ask, ask_secret=lambda _q: TOKEN, out=io.StringIO())
    saved = run(tmp_path, Answers(None, None, None, None, True), talk, fake)
    assert saved.owner == OWNER and saved.inbox == "Inbox/Phone"
    assert questions[:2] == ["A message arrived from Mallory, Telegram user id 555. Is that you? [y/N] ",
                             f"A message arrived from Ada Lovelace (@ada), Telegram user id {OWNER}. Is that you? "
                             "[y/N] "]
    out = talk.out.getvalue()  # type: ignore[attr-defined]
    assert "@BotFather" in out and "@my_engram_bot" in out and SECRET not in out
    read = [body for method, body in fake.calls if method == "getUpdates"]
    assert read[0]["offset"] == -1 and read[1]["offset"] == 5  # what came before setup asked is dropped unread
    assert read[-1]["offset"] == 8  # the setup message is marked as read, so it isn't saved as a capture
    assert fake.calls[-1][0] == "sendMessage" and fake.calls[-1][1]["chat_id"] == OWNER


def test_running_it_again_keeps_what_was_there(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    run(tmp_path, Answers(TOKEN, OWNER, str(tmp_path / "notes"), "Captures", False), console([], ""), FakeBot({}, []))
    talk = console(["", "", "", ""], "")  # keep the owner, vault, inbox and (no) model; Enter keeps the token too
    saved = run(tmp_path, Answers(None, None, None, None, True), talk, FakeBot({}, []))
    assert (saved.owner, saved.inbox) == (OWNER, "Captures") and config.load_token(tmp_path / "config") == TOKEN
    quiet = run(tmp_path, Answers(None, None, None, "Elsewhere", False), console([], ""), FakeBot({}, []))
    assert (quiet.owner, quiet.inbox) == (OWNER, "Elsewhere")  # without questions, only what's given changes


def test_the_token_can_come_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "notes").mkdir()
    monkeypatch.setenv("ENGRAM_BOT_TOKEN", TOKEN)
    saved = run(tmp_path, Answers(None, OWNER, str(tmp_path / "notes"), None, False), console([], ""),
                FakeBot({}, []))
    assert saved.owner == OWNER


@pytest.mark.parametrize(("answers", "complaint"), [
    (Answers(None, OWNER, "/x", None, False), "token is needed"),
    (Answers("not-a-token", OWNER, "/x", None, False), "doesn't look like a bot token"),
    (Answers(TOKEN, None, "/x", None, False), "--owner"),
    (Answers(TOKEN, OWNER, None, None, False), "--vault"),
    (Answers(TOKEN, OWNER, "/no/such/folder/anywhere", None, False), "isn't a folder"),
    (Answers(TOKEN, OWNER, ".", "../escape", False), "inside the vault"),
])
def test_missing_or_wrong_answers_are_explained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: Answers,
                                                complaint: str) -> None:
    monkeypatch.delenv("ENGRAM_BOT_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SetupError, match=complaint):
        run(tmp_path, answers, console([], ""), FakeBot({}, []))
    assert not (tmp_path / "config" / "token").exists()


def test_a_token_telegram_refuses_stops_setup(tmp_path: Path) -> None:
    fake = FakeBot({}, [])
    fake.fail["getMe"] = TelegramError("getMe refused (401): Unauthorized", 401)
    with pytest.raises(SetupError, match="revoked"):
        run(tmp_path, Answers(TOKEN, OWNER, str(tmp_path), None, False), console([], ""), fake)


def test_waiting_for_the_owner_gives_up_in_time(tmp_path: Path) -> None:
    fake = FakeBot({}, [])
    with pytest.raises(SetupError, match="no message arrived"):
        setup.wait_for_owner(fake, console([], ""), 5, ticking())


def test_a_new_setup_writes_the_starter_prefixes_for_you_to_edit(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    talk = console([], "")
    saved = run(tmp_path, Answers(TOKEN, OWNER, str(tmp_path / "notes"), None, False), talk, FakeBot({}, []))
    assert saved.rules == config.STARTER_RULES and saved.morning_summary == "08:00"
    text = (tmp_path / "config" / "config.toml").read_text()
    assert 'todo = { page = "Tasks", style = "task" }' in text and 'journal = { page = "Journal/{date}"' in text
    assert 'morning_summary = "08:00"' in text
    assert "Prefixes: todo: → Tasks.md, idea: → Ideas.md, journal: → Journal/{date}.md\n" in talk.out.getvalue()  # type: ignore[attr-defined]


def test_running_setup_again_keeps_your_prefixes_even_none(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "config").mkdir()
    config.save(tmp_path / "config", config.Settings(owner=OWNER, vault=tmp_path / "notes"), TOKEN)  # phase 1
    talk = console([], "")
    saved = run(tmp_path, Answers(None, None, None, None, False), talk, FakeBot({}, []))
    assert saved.rules == () and "Prefixes" not in talk.out.getvalue()  # type: ignore[attr-defined]


def test_a_config_with_a_mistake_is_never_overwritten(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    run(tmp_path, Answers(TOKEN, OWNER, str(tmp_path / "notes"), None, False), console([], ""), FakeBot({}, []))
    path = tmp_path / "config" / "config.toml"
    edited = path.read_text().replace(
        "[prefixes]", '[prefixes]\nmeds = { page = "Health/Meds", style = "tasks" }\n'
                      'work = { page = "Work/Todo", style = "task" }').replace(
        'link_style = "wikilink"', 'link_style = "markdown"')
    path.write_text(edited)
    with pytest.raises(SetupError, match=r"(?s)style for meds.*won't overwrite.*then run engram setup again"):
        run(tmp_path, Answers(None, OWNER, str(tmp_path / "notes"), None, False), console([], ""), FakeBot({}, []))
    assert path.read_text() == edited  # the typo, the work prefix and markdown links are all still there


def test_unreadable_toml_is_never_overwritten_either(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.toml").write_text("owner = = 5\n")
    with pytest.raises(SetupError, match="isn't valid TOML"):
        run(tmp_path, Answers(TOKEN, OWNER, str(tmp_path), None, False), console([], ""), FakeBot({}, []))
    assert (tmp_path / "config" / "config.toml").read_text() == "owner = = 5\n"


def phase_one_config(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.toml").write_text(f'owner = {OWNER}\nvault = "{tmp_path / "notes"}"\n')
    (tmp_path / "config" / "token").write_text(TOKEN)


@pytest.mark.parametrize(("answer", "added"), [("", True), ("y", True), ("n", False)])
def test_a_config_from_before_prefixes_is_offered_the_starters(tmp_path: Path, answer: str, added: bool) -> None:
    phase_one_config(tmp_path)
    asked: list[str] = []
    answers = iter(["", "", "", answer, ""])  # keep the owner, vault and inbox; the prefixes question; no model

    def ask(question: str) -> str:
        asked.append(question)
        return next(answers)

    talk = Console(ask=ask, ask_secret=lambda _q: "", out=io.StringIO())
    saved = run(tmp_path, Answers(None, None, None, None, True), talk, FakeBot({}, []))
    assert "Add the starter prefixes (todo: → Tasks, idea: → Ideas, journal: → Journal/{date})" in asked[-2]
    assert saved.rules == (config.STARTER_RULES if added else ())
    assert saved.morning_summary == "off"  # an upgrade doesn't switch the summary on
    again = run(tmp_path, Answers(None, None, None, None, True), console(["", "", "", ""], ""), FakeBot({}, []))
    assert again.rules == saved.rules  # asked once: the table is there now


def test_without_questions_the_starters_are_never_added(tmp_path: Path) -> None:
    phase_one_config(tmp_path)
    saved = run(tmp_path, Answers(None, None, None, None, False), console([], ""), FakeBot({}, []))
    assert saved.rules == ()


# ---------- AI filing ----------

KEY = "sk-ant-test-not-real-0123456789"


def with_model(tmp_path: Path, model: str | None, name: str | None = None, url: str | None = None,
               interactive: bool = False) -> Answers:
    (tmp_path / "notes").mkdir(exist_ok=True)
    return Answers(TOKEN, OWNER, str(tmp_path / "notes"), None, interactive, model, name, url)


def test_choosing_claude_keeps_the_key_private_and_files_nightly(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    talk = Console(ask=lambda _q: "", ask_secret=lambda _q: KEY, out=io.StringIO())
    saved = run(tmp_path, with_model(tmp_path, None, interactive=True), talk, FakeBot({}, []))
    assert saved.model is None and saved.filing == "off"  # Enter: no AI filing
    answers = iter(["", "claude", ""])  # the same inbox, claude, and its default model

    talk = Console(ask=lambda _q: next(answers), ask_secret=lambda _q: KEY, out=io.StringIO())
    saved = run(tmp_path, with_model(tmp_path, None, interactive=True), talk, FakeBot({}, []))
    assert saved.model == config.FilingModel("claude", "claude-opus-5-5") and saved.filing == "03:00"
    folder = tmp_path / "config"
    assert config.load_api_key(folder) == KEY and stat.S_IMODE((folder / config.KEY_FILE).stat().st_mode) == 0o600
    assert KEY not in (folder / "config.toml").read_text() and KEY not in talk.out.getvalue()  # type: ignore[attr-defined]
    rules = tmp_path / "notes" / "engram" / "filing-rules.md"
    assert rules.read_text().startswith("# Filing rules") and "AI filing: claude (claude-opus-5-5), each night" \
        in talk.out.getvalue()  # type: ignore[attr-defined]


def test_a_local_model_needs_no_key_and_your_rules_are_never_replaced(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    rules = tmp_path / "notes" / "engram" / "filing-rules.md"
    rules.parent.mkdir(parents=True)
    rules.write_text("mine")
    saved = run(tmp_path, with_model(tmp_path, "ollama", "qwen2.5:7b"), console([], ""), FakeBot({}, []))
    assert saved.model == config.FilingModel("ollama", "qwen2.5:7b", "http://localhost:11434")
    assert config.load_api_key(tmp_path / "config") is None and rules.read_text() == "mine"


def test_setup_warns_when_the_key_would_go_unencrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.KEY_ENV, KEY)
    for url, warned in (("http://models.example:8000/v1", True), ("https://models.example/v1", False),
                        ("http://localhost:1234/v1", False)):
        talk = console([], "")
        run(tmp_path, with_model(tmp_path, "openai", "some-model", url), talk, FakeBot({}, []))
        out = talk.out.getvalue()  # type: ignore[attr-defined]
        assert ("over plain http://, unencrypted" in out) is warned and KEY not in out


def test_a_key_from_the_environment_is_never_written_to_disk(tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.KEY_ENV, KEY)
    saved = run(tmp_path, with_model(tmp_path, "claude", "claude-opus-5-5"), console([], ""), FakeBot({}, []))
    assert saved.model is not None and config.stored_api_key(tmp_path / "config") is None
    assert not (tmp_path / "config" / config.KEY_FILE).exists() and config.load_api_key(tmp_path / "config") == KEY


def answering(reply: str) -> tuple[Console, list[str]]:
    """A console that gives `reply` to every question, and the questions it was asked."""
    asked: list[str] = []

    def ask(question: str) -> str:
        asked.append(question)
        return reply

    return Console(ask=ask, ask_secret=lambda _q: "", out=io.StringIO()), asked


def test_a_key_from_the_environment_is_kept_for_the_service_when_you_say_yes(tmp_path: Path,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.KEY_ENV, KEY)
    for reply, kept in (("n", None), ("", KEY)):
        talk, asked = answering(reply)
        run(tmp_path, with_model(tmp_path, "claude", "claude-opus-5-5", interactive=True), talk, FakeBot({}, []))
        assert config.stored_api_key(tmp_path / "config") == kept
        [question] = [q for q in asked if config.KEY_ENV in q]
        assert "background service" in question and "holds no key" in question and KEY not in question
        assert KEY not in talk.out.getvalue()  # type: ignore[attr-defined]
    folder = tmp_path / "config"
    assert stat.S_IMODE((folder / config.KEY_FILE).stat().st_mode) == 0o600
    talk, asked = answering("")
    run(tmp_path, with_model(tmp_path, "claude", "claude-opus-5-5", interactive=True), talk, FakeBot({}, []))
    assert not any(config.KEY_ENV in q for q in asked)  # already kept: not asked again


def test_without_a_terminal_a_key_only_in_the_environment_is_warned_about(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.KEY_ENV, KEY)
    talk = console([], "")
    run(tmp_path, with_model(tmp_path, "claude", "claude-opus-5-5"), talk, FakeBot({}, []))
    said = talk.out.getvalue()  # type: ignore[attr-defined]
    assert f"⚠ The API key comes from {config.KEY_ENV}, which the background service (engram service install) " \
           "doesn't see" in said and "run engram setup in a terminal" in said and KEY not in said
    assert config.stored_api_key(tmp_path / "config") is None


def test_a_key_file_is_never_taken_away_because_the_variable_is_set(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    run(tmp_path, with_model(tmp_path, "openai", "some-model", "https://openrouter.ai/api/v1"), console([], ""),
        FakeBot({}, []))
    config.save_api_key(tmp_path / "config", "sk-kept-in-the-file")
    monkeypatch.setenv(config.KEY_ENV, KEY)
    talk = console([], "")
    run(tmp_path, with_model(tmp_path, "claude", "claude-opus-5-5"), talk, FakeBot({}, []))  # another provider
    assert config.stored_api_key(tmp_path / "config") == "sk-kept-in-the-file"
    assert "holds a different key" in talk.out.getvalue()  # type: ignore[attr-defined]


def test_a_model_and_its_key_survive_setup_again_until_you_choose_none(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.KEY_ENV, KEY)
    run(tmp_path, with_model(tmp_path, "openai", "some-model", "https://openrouter.ai/api/v1"), console([], ""),
        FakeBot({}, []))
    config.save_api_key(tmp_path / "config", KEY)  # as if pasted at the prompt
    monkeypatch.delenv(config.KEY_ENV)
    again = run(tmp_path, with_model(tmp_path, None), console([], ""), FakeBot({}, []))
    assert again.model == config.FilingModel("openai", "some-model", "https://openrouter.ai/api/v1")
    assert config.load_api_key(tmp_path / "config") == KEY and again.filing == "03:00"
    off = run(tmp_path, with_model(tmp_path, "none"), console([], ""), FakeBot({}, []))
    assert off.model is None and off.filing == "off" and config.load_api_key(tmp_path / "config") is None


def test_a_filing_time_you_chose_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.KEY_ENV, KEY)
    run(tmp_path, with_model(tmp_path, "claude"), console([], ""), FakeBot({}, []))
    path = tmp_path / "config" / "config.toml"
    path.write_text(path.read_text().replace('filing = "03:00"', 'filing = "22:15"'))
    again = run(tmp_path, with_model(tmp_path, "claude", "claude-sonnet-5-5"), console([], ""), FakeBot({}, []))
    assert again.filing == "22:15" and again.model == config.FilingModel("claude", "claude-sonnet-5-5")


@pytest.mark.parametrize(("model", "name", "url", "complaint"), [
    ("claude", None, None, "Claude needs an API key"),
    ("ollama", None, None, "--model-name"),
    ("ollama", "m", "ftp://host", "must be an address"),
])
def test_a_model_that_cant_work_stops_setup_before_anything_is_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                     model: str, name: str | None, url: str | None,
                                                                     complaint: str) -> None:
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    with pytest.raises(SetupError, match=complaint):
        run(tmp_path, with_model(tmp_path, model, name, url), console([], ""), FakeBot({}, []))
    assert not (tmp_path / "config" / "config.toml").exists()


def test_a_wrong_answer_to_which_model_is_asked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    answers = iter(["", "gpt", "ollama", "llama3.2", ""])  # the inbox, a wrong answer, then ollama
    talk = Console(ask=lambda _q: next(answers), ask_secret=lambda _q: "", out=io.StringIO())
    saved = run(tmp_path, with_model(tmp_path, None, interactive=True), talk, FakeBot({}, []))
    assert saved.model == config.FilingModel("ollama", "llama3.2", "http://localhost:11434")
    assert "Please answer none, claude, openai or ollama." in talk.out.getvalue()  # type: ignore[attr-defined]


def test_a_wrong_vault_answer_is_asked_again_and_a_missing_folder_can_be_made(tmp_path: Path) -> None:
    (tmp_path / "a file").write_text("x")
    wanted = tmp_path / "new vault"
    talk = console(["", str(tmp_path / "a file"), str(tmp_path / "nowhere"), "", str(wanted), "y", "", ""], TOKEN)
    saved = run(tmp_path, Answers(None, OWNER, None, None, True), talk, FakeBot({}, []))
    assert saved.vault == wanted.resolve() and (wanted / "inbox").is_dir()
    assert not (tmp_path / "nowhere").exists()  # Enter means no: nothing made by accident
    out = talk.out.getvalue()  # type: ignore[attr-defined]
    assert "is a file, not a folder" in out and "for example" in out


def test_a_question_drops_what_was_typed_before_it_appeared(monkeypatch: pytest.MonkeyPatch) -> None:
    flushed: list[int] = []

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr(termios, "tcflush", lambda _f, how: flushed.append(how))
    assert setup.fresh(lambda q: q.upper())("is that you? ") == "IS THAT YOU? "
    assert flushed == [termios.TCIFLUSH]
