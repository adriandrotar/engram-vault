"""The `engram` command: setup, doctor, run, service, file, undo."""
from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from engram import __version__, ai, config, doctor, filing, service, setup
from engram.ai import ModelError
from engram.apply import ApplyError
from engram.bot import Engram
from engram.capture import Capturer
from engram.config import ConfigError, Settings
from engram.filing import FilingError, Outcome
from engram.telegram import Telegram
from engram.vault import Vault

DESCRIPTION = "Send anything to your own Telegram bot and it lands in your notes vault."


def vault_of(settings: Settings) -> Vault:
    return Vault(settings.vault, settings.inbox, settings.sources, settings.attachments, settings.link_style)


def connector(settings: Settings, folder: Path) -> Callable[[], ai.Model]:
    """Makes the model's connector when a run starts, so a key changed since is picked up."""
    def connect() -> ai.Model:
        if settings.model is None:
            raise ModelError("no model files the inbox yet; run engram setup and choose one")
        return ai.make(settings.model, config.load_api_key(folder))
    return connect


def filer(settings: Settings, folder: Path) -> Callable[[datetime], Outcome] | None:
    """What the bot calls to file the inbox (nightly, or on /file); None when there's no model."""
    if settings.model is None:
        return None
    vault, connect = vault_of(settings), connector(settings, folder)
    return lambda now: filing.file_inbox(vault, settings, connect, config.cache_dir() / filing.STATE_FOLDER, now)


def loaded() -> tuple[Settings, Path]:
    folder = config.config_dir()
    settings = config.load(folder)
    config.check_vault(settings)
    return settings, folder


def file_command(dry_run: bool) -> int:
    """`engram file`: file the inbox now, or with --dry-run show the plan the model proposes and write nothing."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        settings, folder = loaded()
        connect = connector(settings, folder)
        if dry_run:
            notes = filing.notes_to_file(settings)
            if not notes:
                print("Nothing to file: the inbox is empty.")
                return 0
            model = connect()
            print(f"Asking {model.label} about {len(notes)} notes… (nothing will be written)")
            found, errors = filing.propose(settings, model, notes)
            if found is None:
                print("✗ The model's plan couldn't be used, even after a second try:", file=sys.stderr)
                print("\n".join(f"  - {e}" for e in errors), file=sys.stderr)
                return 1
            print("\n".join(filing.describe(found, notes)) + "\n\nThis was a dry run: nothing was written.")
            return 0
        outcome = filing.file_inbox(vault_of(settings), settings, connect,
                                    config.cache_dir() / filing.STATE_FOLDER, datetime.now().astimezone())
    except (ConfigError, ModelError, FilingError) as error:
        print(f"✗ {error}", file=sys.stderr)
        return 1
    if outcome.recovered:
        print(f"· {outcome.recovered}")
    if outcome.notes == 0:
        print("Nothing to file: the inbox is empty.")
    elif outcome.problem:
        print(f"✗ Nothing was filed; the notes stay in the inbox. {outcome.problem}", file=sys.stderr)
        return 1
    else:
        print(f"✓ Filed {outcome.filed} of {outcome.notes} notes ({outcome.kept} kept in the inbox). The review "
              f"list: {settings.vault / filing.REVIEW_PAGE}\n  `engram undo` puts this run back.")
    return 0


def undo_command() -> int:
    try:
        settings, _ = loaded()
        done = filing.undo_last(vault_of(settings), settings, config.cache_dir() / filing.STATE_FOLDER,
                                datetime.now().astimezone())
    except (ConfigError, FilingError, ApplyError) as error:
        print(f"✗ {error}", file=sys.stderr)
        return 1
    print(f"✓ {done}.")
    return 0


def run() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("trafilatura").setLevel(logging.ERROR)  # its notes about odd pages aren't for you
    folder = config.config_dir()
    try:
        settings = config.load(folder)
        token = config.load_token(folder)
        config.check_vault(settings)
    except ConfigError as error:
        print(f"✗ {error}", file=sys.stderr)
        return 1
    incoming = config.private_folder(config.private_folder(config.cache_dir()) / "incoming")  # what you sent, waiting
    engram = Engram(Telegram(token), settings.owner, Capturer(vault_of(settings), settings), incoming,
                    filer(settings, folder))
    try:
        engram.run_forever()
    except KeyboardInterrupt:
        logging.getLogger("engram").info("stopped")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="engram", description=DESCRIPTION)
    top.add_argument("--version", action="version", version=f"engram {__version__}")
    commands = top.add_subparsers(dest="command", required=True, metavar="command")
    made = commands.add_parser("setup", help="connect your bot, your Telegram account and your vault",
                               description="Asks for anything not given as a flag.")
    made.add_argument("--token", help="the bot token from @BotFather (safer: set ENGRAM_BOT_TOKEN, or let setup "
                                      "ask, so it stays out of your shell history)")
    made.add_argument("--owner", type=int, help="your Telegram user id (setup can find it for you)")
    made.add_argument("--vault", help="the folder your notes are in")
    made.add_argument("--inbox", help="the folder inside the vault captures go to (default: inbox)")
    made.add_argument("--model", choices=["none", *config.PROVIDERS],
                      help="the model that files the inbox (optional): claude, openai (any OpenAI-compatible API), "
                           "ollama, or none; its API key comes from ENGRAM_API_KEY, or setup asks")
    made.add_argument("--model-name", help="the model's name at that service (Claude: claude-opus-5-5 unless given)")
    made.add_argument("--model-url", help="where an openai or ollama service is reached")
    made.add_argument("--no-input", action="store_true", help="never ask; fail if something is missing")
    commands.add_parser("doctor", help="check what's set up and installed, and how to install what's missing")
    commands.add_parser("run", help="run Engram in this terminal (Ctrl-C stops it)")
    filed = commands.add_parser("file", help="file the inbox now with your model",
                                description="The model proposes a plan; Engram checks it, snapshots what it touches, "
                                            "applies it whole and adds a section to engram/review.md.")
    filed.add_argument("--dry-run", action="store_true", help="show the plan the model proposes; write nothing")
    commands.add_parser("undo", help="put the last filing run back, if nothing it touched has changed since")
    background = commands.add_parser("service", help="run Engram in the background (launchd or systemd)")
    background.add_argument("action", choices=["install", "remove"])
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    match args.command:
        case "setup":
            interactive = not args.no_input and sys.stdin.isatty()
            return setup.main(setup.Answers(args.token, args.owner, args.vault, args.inbox, interactive, args.model,
                                            args.model_name, args.model_url))
        case "doctor":
            return doctor.main()
        case "run":
            return run()
        case "file":
            return file_command(bool(args.dry_run))
        case "undo":
            return undo_command()
        case _:
            return service.main(str(args.action))


if __name__ == "__main__":
    sys.exit(main())
