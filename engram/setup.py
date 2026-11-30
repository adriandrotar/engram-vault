"""`engram setup`: the bot token, whose messages to save, and which vault to save them in.

Every answer can also be given as a flag, for scripts and Docker. The token is read without echoing it, checked with
Telegram, and stored in a file only you can read; it is never printed or logged.

A new config.toml also gets a starter set of prefixes (todo, idea, journal), written out in full so you can see and
change them, and the morning summary at 08:00. Running setup again keeps whatever prefixes you have; a config from
before prefixes existed is offered the starter set (one question, never added unasked). A config.toml that can't be
read is never overwritten: setup stops and says what to put right.

AI filing is optional: setup asks which model (Claude, an OpenAI-compatible API, Ollama, or none), and for its API
key if it needs one, kept like the token. A key given in ENGRAM_API_KEY isn't seen by the background service, so
setup offers to keep it in the key file too (and warns when it can't ask). Choosing a model for the first time sets
the nightly filing to 03:00 and writes a starter filing-rules page into the vault, for you to edit.
"""
from __future__ import annotations

import contextlib
import getpass
import os
import sys
import termios
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TextIO

from engram import ai, config, filing
from engram.config import (
    DEFAULT_NAMES,
    DEFAULT_URLS,
    PROVIDERS,
    STARTER_RULES,
    ConfigError,
    FilingModel,
    Rule,
    Settings,
)
from engram.telegram import Bot, Json, Telegram, TelegramError, explain, field, updates_of
from engram.vault import create_exactly

WAIT_FOR_OWNER_S = 300
NIGHTLY = "03:00"  # when the inbox is filed, once a model is first chosen
KEY_HELP = {"claude": "Anthropic API key (from console.anthropic.com)",
            "openai": "API key (press Enter for none, as for LM Studio)"}

BOTFATHER = """\
First, your own bot. In Telegram:
  1. Open a chat with @BotFather and send /newbot.
  2. Give it a name (anything) and a username ending in "bot".
  3. BotFather answers with a token like 123456789:AA... Paste it below (it won't show as you type).
"""


class SetupError(Exception):
    """Setup can't carry on; the message says why."""


@dataclass(frozen=True)
class Answers:
    """What was given as flags; None means ask."""
    token: str | None
    owner: int | None
    vault: str | None
    inbox: str | None
    interactive: bool
    model: str | None = None  # claude, openai, ollama or none
    model_name: str | None = None
    model_url: str | None = None


@dataclass
class Console:
    """Where questions go and answers come from; tests swap these out."""
    ask: Callable[[str], str]
    ask_secret: Callable[[str], str]
    out: TextIO


def fresh(read: Callable[[str], str]) -> Callable[[str], str]:
    """`read`, but first dropping anything typed before the question appeared (an extra Enter after pasting the
    token, or keys pressed while waiting for Telegram), so it can't answer a question nobody has read yet."""
    def ask(question: str) -> str:
        if sys.stdin.isatty():
            with contextlib.suppress(termios.error, OSError):
                termios.tcflush(sys.stdin, termios.TCIFLUSH)
        return read(question)
    return ask


def terminal() -> Console:
    return Console(fresh(input), fresh(getpass.getpass), sys.stdout)


def bot_name(bot: Bot) -> str:
    """The bot's @username, which also proves the token works."""
    try:
        me = bot.call("getMe", {}, timeout=20)
    except TelegramError as error:
        raise SetupError(explain(error)) from None
    return field(me, "username", str)


def person(sender: Json) -> str:
    name = " ".join(str(sender.get(k) or "") for k in ("first_name", "last_name")).strip() or "someone"
    return f"{name} (@{sender['username']})" if sender.get("username") else name


def wait_for_owner(bot: Bot, console: Console, deadline_s: float, clock: Callable[[], float]) -> int:
    """The id of whoever sends the bot a private message now, once they confirm it's them. Messages sent before
    setup asked are dropped first (anyone could have written to the bot by then). The message itself is then
    marked as read, so it isn't saved as a capture when Engram starts."""
    try:  # -1: only the latest update, and Telegram forgets every one before it; that one is skipped too
        backlog = updates_of(bot.call("getUpdates", {"offset": -1, "timeout": 0}, timeout=20))
    except TelegramError as error:
        raise SetupError(explain(error)) from None
    offset, end = max((int(u["update_id"]) + 1 for u in backlog), default=0), clock() + deadline_s
    while clock() < end:
        try:
            updates = updates_of(bot.call("getUpdates", {"offset": offset, "timeout": 20,
                                                         "allowed_updates": ["message"]}, timeout=35))
        except TelegramError as error:
            raise SetupError(explain(error)) from None
        for update in updates:
            offset = int(update["update_id"]) + 1
            message = update.get("message")
            sender = message.get("from") if isinstance(message, dict) else None
            chat = message.get("chat") if isinstance(message, dict) else None
            if not isinstance(sender, dict) or not isinstance(chat, dict) or chat.get("type") != "private":
                continue
            answer = console.ask(f"A message arrived from {person(sender)}, Telegram user id {int(sender['id'])}. "
                                 "Is that you? [y/N] ").strip().lower()
            if answer in ("y", "yes"):
                # Marks it as read. If that fails, at worst the setup message is saved as a first thought.
                with contextlib.suppress(TelegramError):
                    bot.call("getUpdates", {"offset": offset, "timeout": 0}, timeout=20)
                return int(sender["id"])
    raise SetupError("no message arrived in time; run engram setup again, or give your id with --owner")


def ask_token(answers: Answers, current: str | None, console: Console) -> str:
    token = answers.token or os.environ.get("ENGRAM_BOT_TOKEN", "").strip() or None
    if token is None and current:
        token = current if not answers.interactive else (
            console.ask_secret("Bot token (press Enter to keep the current one): ").strip() or current)
    if token is None and answers.interactive:
        print(BOTFATHER, file=console.out)
        token = console.ask_secret("Bot token: ").strip()
    if not token:
        raise SetupError("the bot token is needed: give --token, or set ENGRAM_BOT_TOKEN")
    if not config.looks_like_token(token):
        raise SetupError("that doesn't look like a bot token from @BotFather (it's like 123456789:AA…)")
    return token


def ask_owner(answers: Answers, current: Settings | None, bot: Bot, name: str, console: Console,
              clock: Callable[[], float]) -> int:
    if answers.owner is not None:
        return answers.owner
    if not answers.interactive:
        if current is not None:
            return current.owner
        raise SetupError("your Telegram user id is needed: give --owner")
    if current is not None:
        keep = console.ask(f"Keep saving messages from Telegram user {current.owner}? [Y/n] ").strip().lower()
        if keep in ("", "y", "yes"):
            return current.owner
    print(f"\nNow open Telegram, find @{name} and send it any message, such as \"hello\".\n"
          "That tells Engram which account is yours: it will answer no one else.\n"
          f"Waiting up to {WAIT_FOR_OWNER_S // 60} minutes…", file=console.out)
    return wait_for_owner(bot, console, WAIT_FOR_OWNER_S, clock)


def ask_vault(answers: Answers, current: Settings | None, console: Console) -> Path:
    given = answers.vault
    if given is None and answers.interactive:
        return ask_vault_until_found(current, console)
    if not given and current is not None:
        return current.vault
    if not given:
        raise SetupError("the vault folder is needed: give --vault")
    vault = Path(given).expanduser().resolve()
    if not vault.is_dir():
        raise SetupError(f"{vault} isn't a folder; give the folder your notes are in")
    return vault


def ask_vault_until_found(current: Settings | None, console: Console) -> Path:
    """Asks until the answer is a folder, offering to make one that isn't there yet, so a slip here doesn't throw
    away the token and the owner already given."""
    hint = f" [{current.vault}]" if current else ""
    while True:
        given = console.ask(f"Your vault (the folder your notes are in){hint}: ").strip() or (
            str(current.vault) if current else "")
        if not given:
            print("  The vault is the folder your notes are in, for example ~/Documents/Notes.", file=console.out)
            continue
        vault = Path(given).expanduser().resolve()
        if vault.is_dir():
            return vault
        if vault.exists():
            print(f"  {vault} is a file, not a folder.", file=console.out)
            continue
        make = console.ask(f"  {vault} isn't there yet. Make it? [y/N] ").strip().lower()
        if make in ("y", "yes"):
            vault.mkdir(parents=True)
            return vault


def ask_inbox(answers: Answers, current: Settings | None, console: Console) -> str:
    default = current.inbox if current else "inbox"
    given = answers.inbox
    if given is None and answers.interactive:
        given = console.ask(f"Inbox folder inside the vault [{default}]: ").strip()
    try:
        return config.relative_folder(given or default, "the inbox")
    except ConfigError as error:
        raise SetupError(str(error)) from None


def ask_prefixes(answers: Answers, current: Settings | None, folder: Path, console: Console) -> tuple[Rule, ...]:
    """The starter prefixes for a new config; for one from before prefixes existed, only if the person says so."""
    if current is None:
        return STARTER_RULES
    if config.declares_prefixes(folder) or not answers.interactive:
        return current.rules
    starters = ", ".join(f"{rule.prefix}: → {rule.page}" for rule in STARTER_RULES)
    answer = console.ask(f"Add the starter prefixes ({starters})? You can change them in config.toml. [Y/n] ")
    return STARTER_RULES if answer.strip().lower() in ("", "y", "yes") else current.rules


def ask_provider(answers: Answers, have: FilingModel | None, console: Console) -> str | None:
    """Which model files the inbox: a provider, "none", or None to keep things as they are."""
    if answers.model is not None or not answers.interactive:
        return answers.model
    current = have.provider if have else "none"
    print("\nAI filing (optional): each night a model you choose files what's waiting in the inbox into your\n"
          "pages. It sees only your filing rules, the names and headings of your pages, and the inbox notes.",
          file=console.out)
    while True:
        reply = console.ask(f"Which model? none, claude, openai (any OpenAI-compatible API) or ollama "
                            f"[{current}]: ").strip().lower() or current
        if reply in ("none", *PROVIDERS):
            return reply
        print("  Please answer none, claude, openai or ollama.", file=console.out)


def ask_model(answers: Answers, have: FilingModel | None, folder: Path,
              console: Console) -> tuple[FilingModel | None, str | None]:
    """The filing model and the API key to keep for it (None: none kept)."""
    current_key = config.stored_api_key(folder)  # what's on disk; ENGRAM_API_KEY goes there only if you say so
    provider = ask_provider(answers, have, console)
    if provider is None:
        return have, current_key
    if provider == "none":
        return None, None
    same = have is not None and have.provider == provider
    name = answers.model_name or (have.name if same and have else DEFAULT_NAMES.get(provider, ""))
    if answers.model_name is None and answers.interactive:
        hint = f" [{name}]" if name else " (as the service names it)"
        name = console.ask(f"Model{hint}: ").strip() or name
    if not name:
        raise SetupError(f"the model's name at {provider} is needed: give --model-name")
    url = answers.model_url or (have.url if same and have else DEFAULT_URLS.get(provider, ""))
    if provider != "claude" and answers.model_url is None and answers.interactive:
        url = console.ask(f"Where {provider} is reached [{url}]: ").strip() or url
    from_env = os.environ.get(config.KEY_ENV, "").strip()
    key = current_key if same or from_env else None  # a key file is never taken away because the variable is set
    if provider in KEY_HELP and answers.interactive and not from_env:
        keep = " (press Enter to keep the current one)" if key else ""
        key = console.ask_secret(f"{KEY_HELP[provider]}{keep}: ").strip() or key
    if provider in KEY_HELP and from_env and from_env != key and keep_env_key(folder, key, answers.interactive,
                                                                              console):
        key = from_env
    if provider == "claude" and not (key or from_env):
        raise SetupError("Claude needs an API key: set ENGRAM_API_KEY, or run setup in a terminal to paste it")
    try:
        model = config.parse_model({"provider": provider, "name": name, **({"url": url} if url else {})},
                                   Path("the answers"))
    except ConfigError as error:
        raise SetupError(str(error)) from None
    if provider != "ollama" and ai.unencrypted_key(model.url, key or from_env):
        print(ai.unencrypted_warning(model), file=console.out)
    return model, (key if provider != "ollama" else None)


def keep_env_key(folder: Path, stored: str | None, interactive: bool, console: Console) -> bool:
    """Whether to keep the key from ENGRAM_API_KEY in the key file too. The background service doesn't see the
    variable, so without the file its filing has no key (or the one the file had). Asked in a terminal; otherwise
    a warning says how to put it right. The key itself is never shown."""
    held = "a different key" if stored else "no key"
    why = (f"The API key comes from {config.KEY_ENV}, which the background service (engram service install) "
           f"doesn't see: it reads {folder / config.KEY_FILE}, which holds {held}.")
    if interactive:
        reply = console.ask(f"{why}\nKeep the key from {config.KEY_ENV} there too, readable only by you? [Y/n] ")
        return reply.strip().lower() in ("", "y", "yes")
    print(f"⚠ {why} Its filing will fail until the key is kept there: run engram setup in a terminal and say yes "
          "when it offers to keep it.", file=console.out)
    return False


def write_rules_page(vault: Path) -> Path:
    """The starter filing-rules page, unless there is one (yours is never replaced)."""
    page = vault / filing.RULES_PAGE
    with contextlib.suppress(FileExistsError):
        create_exactly(page, filing.STARTER_RULES.encode())
    return page


def existing(folder: Path) -> Settings | None:
    """The settings already there, or None when there are none yet. A config that's there but can't be read stops
    setup: writing a fresh one over it would lose everything else in it."""
    path = folder / config.CONFIG_FILE
    if not path.exists():
        return None
    try:
        return config.load(folder)
    except ConfigError as error:
        raise SetupError(f"{error}\n  Setup won't overwrite {path}: put that right (or move the file aside to start "
                         "afresh), then run engram setup again") from None


def run(answers: Answers, folder: Path, console: Console, make_bot: Callable[[str], Bot],
        clock: Callable[[], float]) -> Settings:
    current = existing(folder)
    try:
        current_token: str | None = config.load_token(folder)
    except ConfigError:
        current_token = None
    token = ask_token(answers, current_token, console)
    bot = make_bot(token)
    name = bot_name(bot)
    print(f"✓ The token works: your bot is @{name}", file=console.out)
    owner = ask_owner(answers, current, bot, name, console, clock)
    vault = ask_vault(answers, current, console)
    inbox = ask_inbox(answers, current, console)
    rules = ask_prefixes(answers, current, folder, console)
    model, key = ask_model(answers, current.model if current else None, folder, console)
    base = current if current is not None else Settings(owner=owner, vault=vault, morning_summary="08:00")
    nightly = base.filing if model is not None else "off"
    if model is not None and (current is None or current.model is None) and base.filing.strip().lower() == "off":
        nightly = NIGHTLY
    settings = replace(base, owner=owner, vault=vault, inbox=inbox, rules=rules, model=model, filing=nightly)
    (vault / inbox).mkdir(parents=True, exist_ok=True)
    config.save(folder, settings, token)
    config.save_api_key(folder, key)
    if model is not None:
        rules_page = write_rules_page(vault)
        at = config.clock_time(settings.filing, "filing")
        when = f"each night at {at:%H:%M}" if at else "when you ask (/file in Telegram, or engram file)"
        print(f"✓ AI filing: {model.provider} ({model.name}), {when}. Tell it how you like things filed in\n"
              f"  {rules_page}" + ("; the API key is kept apart, readable only by you" if key else ""),
              file=console.out)
    prefixes = ", ".join(f"{r.prefix}: → {config.page_pattern(r.page)}" for r in settings.rules)
    print(f"✓ Saved. Captures from Telegram user {owner} go to {vault / inbox}\n"
          + (f"  Prefixes: {prefixes}\n" if prefixes else "")
          + f"  Settings: {folder / config.CONFIG_FILE} (the token is kept apart, readable only by you)\n\n"
          "Next: `engram doctor` to check the engines, then `engram run` to try it, or `engram service install`\n"
          "to keep it running in the background.", file=console.out)
    # A greeting is nice to have; Telegram refuses it until the owner has written to the bot.
    with contextlib.suppress(TelegramError):
        bot.call("sendMessage", {"chat_id": owner, "text": "✓ Engram is set up. Send me anything and it goes "
                                                         "into your notes once Engram is running."}, timeout=20)
    return settings


def main(answers: Answers) -> int:
    try:
        run(answers, config.config_dir(), terminal(), Telegram, time.monotonic)
    except (SetupError, ConfigError) as error:
        print(f"✗ {error}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nSetup stopped; nothing was changed.", file=sys.stderr)
        return 1
    return 0
