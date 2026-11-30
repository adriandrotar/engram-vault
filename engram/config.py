"""Engram's settings: where they live on each system, reading them, and writing them.

Two files in the config folder (`~/Library/Application Support/engram` on a Mac, `$XDG_CONFIG_HOME/engram` or
`~/.config/engram` on Linux; `ENGRAM_CONFIG_DIR` moves it, which is what the Docker image does):

- `config.toml`: the owner's Telegram user id, the vault and its folders, the prefixes that send a message straight
  to a page, when the morning summary comes, and the model that files the inbox (if any). Nothing secret.
- `token`: the bot token on its own, readable only by you (mode 600). It is never printed or logged.
- `api-key`: the filing model's API key, if it needs one, kept the same way. `ENGRAM_API_KEY` can give it instead.
"""
from __future__ import annotations

import os
import platform
import re
import string
import tomllib
import unicodedata
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path

MAC = platform.system() == "Darwin"
CONFIG_FILE, TOKEN_FILE, KEY_FILE = "config.toml", "token", "api-key"
KEY_ENV = "ENGRAM_API_KEY"
LINK_STYLES = ("wikilink", "markdown")
STYLES = ("task", "bullet", "entry")  # how a prefix's line is written on its page: - [ ] …, - …, or a timed entry
PLACEHOLDERS = ("date", "year", "month")  # in a page's name: 2026-11-30, 2026, 11
CLOCK = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
RULE_FIX = 'such as todo = { page = "Tasks", style = "task" }'
# The services a filing model can come from, the model each starts with (only where one can sensibly be chosen for
# you), and where each is reached unless the config says otherwise.
PROVIDERS = ("claude", "openai", "ollama")
DEFAULT_NAMES = {"claude": "claude-opus-5-5"}
DEFAULT_URLS = {"openai": "https://api.openai.com/v1", "ollama": "http://localhost:11434"}
MODEL_FIX = 'such as provider = "claude", or provider = "ollama" with name = "llama3.2"'


class ConfigError(Exception):
    """A setting is missing or wrong; the message says which, and how to put it right."""


@dataclass(frozen=True)
class Rule:
    """A message starting with "prefix:" goes straight to `page` instead of the inbox."""
    prefix: str  # the word, in lower case: "todo"
    page: str  # inside the vault, as written in the config; ".md" is added, {date}/{year}/{month} filled in
    style: str  # task, bullet or entry


# What `engram setup` writes into a new config.toml, for the person to see and change.
STARTER_RULES = (
    Rule("todo", "Tasks", "task"),
    Rule("idea", "Ideas", "bullet"),
    Rule("journal", "Journal/{date}", "entry"),
)


@dataclass(frozen=True)
class FilingModel:
    """The model that files the inbox (level 2): which service, which model there, and where it's reached."""
    provider: str  # claude, openai (any OpenAI-compatible API) or ollama
    name: str  # the model's name at that service: "claude-opus-5-5", "gpt-…", "llama3.2"
    url: str = ""  # openai and ollama: the service's address; claude: none


@dataclass(frozen=True)
class Settings:
    owner: int  # the one Telegram user id Engram answers
    vault: Path  # the notes vault: a folder of Markdown files
    inbox: str = "inbox"  # where capture notes land, inside the vault
    sources: str = "engram/sources"  # full texts: articles, video captions
    attachments: str = "engram/attachments"  # images, voice recordings, files
    link_style: str = "wikilink"  # how notes link what's saved with them: [[...]] (Obsidian) or [...](...)
    voice_language: str = "auto"  # what voice notes are spoken in ("en", "de", …); "auto": Whisper works it out
    ocr_languages: str = "eng"  # Tesseract's languages for text in images ("eng+deu"); a Mac's Vision needs none
    caption_languages: tuple[str, ...] = ("en",)  # YouTube captions to prefer; else the video's own language
    morning_summary: str = "off"  # when the summary of what came in is sent, local time; setup writes "08:00"
    rules: tuple[Rule, ...] = ()  # prefixes that go straight to a page; none: everything goes to the inbox
    filing: str = "off"  # when the inbox is filed each night, local time; setup writes "03:00" with a model
    model: FilingModel | None = None  # the model that files the inbox; None: no AI filing


def config_dir() -> Path:
    if os.environ.get("ENGRAM_CONFIG_DIR"):
        return Path(os.environ["ENGRAM_CONFIG_DIR"])
    if MAC:
        return Path.home() / "Library" / "Application Support" / "engram"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "engram"


def cache_dir() -> Path:
    """Downloaded speech models and received files waiting to be saved. `ENGRAM_CACHE` moves it."""
    if os.environ.get("ENGRAM_CACHE"):
        return Path(os.environ["ENGRAM_CACHE"])
    if MAC:
        return Path.home() / "Library" / "Caches" / "engram"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "engram"


def looks_like_token(token: str) -> bool:
    """BotFather's tokens are "<digits>:<letters, digits, - and _>"."""
    bot_id, _, secret = token.partition(":")
    return bot_id.isdigit() and len(secret) >= 20 and all(c.isalnum() or c in "-_" for c in secret)


def relative_folder(name: str, what: str) -> str:
    """A folder inside the vault, as written in the config: never absolute, never climbing out with "..". """
    cleaned = name.strip().rstrip("/")
    if not cleaned or Path(cleaned).is_absolute() or ".." in Path(cleaned).parts:
        raise ConfigError(f"{what} must be a folder inside the vault, such as \"inbox\" (got {name!r})")
    return cleaned


def page_file(template: str, day: date) -> str:
    """A rule's page on a given day, inside the vault: "Journal/{date}" -> "Journal/2026-11-30.md"."""
    filled = template.strip().format(date=day.isoformat(), year=f"{day:%Y}", month=f"{day:%m}")
    return filled if filled.lower().endswith(".md") else f"{filled}.md"


def page_pattern(template: str) -> str:
    """A rule's page as written, for showing: "Journal/{date}" -> "Journal/{date}.md", a new page each day."""
    page = template.strip()
    return page if page.lower().endswith(".md") else f"{page}.md"


def normalized(text: str) -> str:
    """How prefixes are compared, in the config and in messages alike: composed Unicode (NFC), lower case."""
    return unicodedata.normalize("NFC", text).lower()


def page_template(page: str, prefix: str) -> str:
    """A rule's page as written, checked: inside the vault, and only {date}, {year} or {month} filled in."""
    fix = f'set the page for {prefix}: to a page inside the vault, such as "Tasks" or "Journal/{{date}}"'
    if any(unicodedata.category(c) in ("Cc", "Zl", "Zp") for c in page):
        raise ConfigError(f"the page {page!r} for {prefix}: has a control character or line break in it; {fix}")
    try:
        fields = [(name, spec, conversion) for _, name, spec, conversion in string.Formatter().parse(page)
                  if name is not None]
    except ValueError:
        raise ConfigError(f"the page {page!r} for {prefix}: has a stray {{ or }}; {fix}") from None
    for name, spec, conversion in fields:
        if name not in PLACEHOLDERS or spec or conversion:
            raise ConfigError(f"the page {page!r} for {prefix}: uses {{{name}}}; only {{date}}, {{year}} and "
                              "{month} can be filled in")
    sample = Path(page_file(page, date(2000, 1, 1)))
    if not page.strip() or page.strip().endswith("/") or sample.is_absolute() or ".." in sample.parts \
            or sample.name.lower() == ".md":
        raise ConfigError(f"the page {page!r} for {prefix}: isn't inside the vault; {fix}")
    return page.strip()


def prefix_word(word: str) -> str:
    """A prefix as written in the config: one word in any alphabet (letters with their accents and vowel signs,
    digits, - and _, with at least one letter or digit), compared as `normalized` says."""
    cleaned = normalized(word.strip())
    allowed = all(c.isalnum() or c in "-_" or unicodedata.category(c).startswith("M") for c in cleaned)
    if not allowed or len(cleaned) > 30 or not any(c.isalnum() for c in cleaned):
        raise ConfigError(f"the prefix {word!r} must be one word, such as todo or idea: letters or digits in any "
                          "alphabet, with - or _ if you like, and no spaces")
    return cleaned


def parse_rules(table: object, where: Path) -> tuple[Rule, ...]:
    if not isinstance(table, dict):
        raise ConfigError(f"[prefixes] in {where} must be a table of prefixes, {RULE_FIX}")
    rules: dict[str, Rule] = {}
    for word, value in table.items():
        prefix = prefix_word(word)
        if not isinstance(value, dict):
            raise ConfigError(f"{word} in [prefixes] in {where} must name a page and a style, {RULE_FIX}")
        unknown = sorted(set(value) - {"page", "style"})
        if unknown:
            raise ConfigError(f"{word} in [prefixes] in {where} has {', '.join(unknown)}, which Engram doesn't know; "
                              "a prefix takes only page and style")
        page, style = value.get("page"), value.get("style")
        if not isinstance(page, str):
            raise ConfigError(f"{word} in [prefixes] in {where} needs a page in quotes, {RULE_FIX}")
        if style not in STYLES:
            raise ConfigError(f"the style for {word}: in {where} must be one of: {', '.join(STYLES)} "
                              f"(got {style!r})")
        if prefix in rules:
            raise ConfigError(f"the prefix {prefix}: is in [prefixes] in {where} twice; keep one")
        rules[prefix] = Rule(prefix, page_template(page, prefix), str(style))
    return tuple(rules.values())


def declares_prefixes(folder: Path) -> bool:
    """Whether config.toml has a [prefixes] table at all, even an empty one (phase 1 configs have none)."""
    try:
        return "prefixes" in tomllib.loads((folder / CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return False


def clock_time(value: str, setting: str = "morning_summary") -> time | None:
    """"08:00" -> 08:00; "off" -> None."""
    if value.strip().lower() == "off":
        return None
    found = CLOCK.fullmatch(value.strip())
    if not found:
        raise ConfigError(f'{setting} must be a time such as "08:00", or "off" (got {value!r})')
    return time(int(found.group(1)), int(found.group(2)))


def service_url(value: str, what: str) -> str:
    """A service's address: http or https, with nothing after it that could smuggle in more."""
    cleaned = value.strip().rstrip("/")
    if not re.fullmatch(r"https?://[^\s/?#@]+(/[^\s?#]*)?", cleaned):
        raise ConfigError(f"{what} must be an address such as http://localhost:11434 or https://api.openai.com/v1 "
                          f"(got {value!r})")
    return cleaned


def parse_model(table: object, where: Path) -> FilingModel:
    if not isinstance(table, dict):
        raise ConfigError(f"[model] in {where} must be a table, {MODEL_FIX}")
    unknown = sorted(set(table) - {"provider", "name", "url"})
    if unknown:
        raise ConfigError(f"[model] in {where} has {', '.join(unknown)}, which Engram doesn't know; it takes "
                          "provider, name and url")
    provider = table.get("provider")
    if provider not in PROVIDERS:
        raise ConfigError(f"provider in [model] in {where} must be one of: {', '.join(PROVIDERS)} (got {provider!r})")
    name = table.get("name", DEFAULT_NAMES.get(str(provider), ""))
    if not isinstance(name, str) or not name.strip() or not all(c.isprintable() and not c.isspace() for c in name):
        raise ConfigError(f"name in [model] in {where} must be the model's name at {provider}, in quotes, such as "
                          f"\"{DEFAULT_NAMES.get(str(provider), 'llama3.2')}\"")
    url = table.get("url", DEFAULT_URLS.get(str(provider), ""))
    if not isinstance(url, str):
        raise ConfigError(f"url in [model] in {where} must be text in quotes")
    if provider == "claude":
        if url:
            raise ConfigError(f"[model] in {where}: Claude takes no url; leave it out")
        return FilingModel(str(provider), name.strip())
    return FilingModel(str(provider), name.strip(), service_url(url, f"url in [model] in {where}"))


def parse(data: dict[str, object], where: Path) -> Settings:
    owner = data.get("owner")
    if not isinstance(owner, int) or isinstance(owner, bool) or owner <= 0:
        raise ConfigError(f"owner in {where} must be your Telegram user id (a number); run: engram setup")
    vault = data.get("vault")
    if not isinstance(vault, str) or not vault:
        raise ConfigError(f"vault in {where} must be the path to your notes folder; run: engram setup")
    text: dict[str, str] = {}
    for key in ("inbox", "sources", "attachments", "link_style", "voice_language", "ocr_languages",
                "morning_summary", "filing"):
        value = data.get(key, getattr(Settings, key))
        if not isinstance(value, str):
            raise ConfigError(f"{key} in {where} must be text in quotes")
        text[key] = value
    for key in ("inbox", "sources", "attachments"):
        text[key] = relative_folder(text[key], key)
    if text["link_style"] not in LINK_STYLES:
        raise ConfigError(f"link_style in {where} must be one of: {', '.join(LINK_STYLES)}")
    captions = data.get("caption_languages", list(Settings.caption_languages))
    if not isinstance(captions, list) or not all(isinstance(c, str) and c for c in captions):
        raise ConfigError(f'caption_languages in {where} must be a list of language codes, such as ["en", "de"]')
    clock_time(text["morning_summary"])
    clock_time(text["filing"], "filing")
    rules = parse_rules(data.get("prefixes", {}), where)
    model = parse_model(data["model"], where) if "model" in data else None
    return Settings(owner=owner, vault=Path(vault).expanduser(), caption_languages=tuple(captions), rules=rules,
                    model=model, **text)


def load(folder: Path) -> Settings:
    path = folder / CONFIG_FILE
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"Engram isn't set up yet ({path} is missing); run: engram setup") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"{path} isn't valid TOML: {error}") from None
    return parse(data, path)


def load_token(folder: Path) -> str:
    path = folder / TOKEN_FILE
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise ConfigError(f"the bot token is missing ({path}); run: engram setup") from None
    if not looks_like_token(token):
        raise ConfigError(f"{path} doesn't hold a bot token from @BotFather; run: engram setup")
    return token


def load_api_key(folder: Path) -> str | None:
    """The filing model's API key: ENGRAM_API_KEY if it's set, else the api-key file; None when there's neither."""
    if os.environ.get(KEY_ENV, "").strip():
        return os.environ[KEY_ENV].strip()
    try:
        key = (folder / KEY_FILE).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return key or None


def stored_api_key(folder: Path) -> str | None:
    """The key in the api-key file only (ENGRAM_API_KEY is copied there only when you say yes to setup's offer)."""
    try:
        return (folder / KEY_FILE).read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def save_api_key(folder: Path, key: str | None) -> None:
    """Keep the key readable only by you; with None, a key kept before is taken away (a model that needs none)."""
    if key is None:
        (folder / KEY_FILE).unlink(missing_ok=True)
        return
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    write_private(folder / KEY_FILE, key + "\n")


def check_vault(settings: Settings) -> None:
    if not settings.vault.is_dir():
        raise ConfigError(f"the vault folder {settings.vault} doesn't exist (or isn't a folder)")


def toml_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    visible = "".join(c if c.isprintable() else "\\u%04x" % ord(c) for c in escaped)  # noqa: UP031
    return '"' + visible + '"'


def toml_key(word: str) -> str:
    """A table key: bare when TOML allows it, else quoted (a prefix in another alphabet)."""
    return word if re.fullmatch(r"[A-Za-z0-9_-]+", word) else toml_string(word)


def model_lines(model: FilingModel | None) -> list[str]:
    """The [model] table, or, with none, what one looks like, to uncomment."""
    head = ["", "# AI filing: the model that files the inbox each night at the time in `filing` (see the README).",
            "# provider: \"claude\", \"openai\" (any OpenAI-compatible API: OpenAI, OpenRouter, LM Studio…) or "
            "\"ollama\".", "# name: the model's name there. url: where an openai or ollama service is reached."]
    if model is None:
        return [*head, "# [model]", '# provider = "ollama"', '# name = "llama3.2"', '# url = "http://localhost:11434"']
    lines = [*head, "[model]", f"provider = {toml_string(model.provider)}", f"name = {toml_string(model.name)}"]
    return lines + ([f"url = {toml_string(model.url)}"] if model.url else [])


def render(settings: Settings) -> str:
    captions = ", ".join(toml_string(c) for c in settings.caption_languages)
    rules = [f"{toml_key(r.prefix)} = {{ page = {toml_string(r.page)}, style = {toml_string(r.style)} }}"
             for r in settings.rules]
    if not rules:  # none in use: the starter set as examples, to uncomment
        rules = [f"# {toml_key(r.prefix)} = {{ page = {toml_string(r.page)}, style = {toml_string(r.style)} }}"
                 for r in STARTER_RULES]
    return "\n".join([
        "# Engram's settings. The bot token is kept apart, in the file \"token\" next to this one.",
        "# Folders are inside the vault. Run `engram doctor` after a change to check it.",
        "",
        f"owner = {settings.owner}  # the only Telegram user Engram answers",
        f"vault = {toml_string(str(settings.vault))}",
        f"inbox = {toml_string(settings.inbox)}  # a note per capture lands here",
        f"sources = {toml_string(settings.sources)}  # full texts of articles and video captions",
        f"attachments = {toml_string(settings.attachments)}  # images, voice recordings and files",
        f"link_style = {toml_string(settings.link_style)}  # \"wikilink\" ([[...]], Obsidian) or \"markdown\"",
        f"voice_language = {toml_string(settings.voice_language)}  # \"auto\", or a code such as \"en\" or \"de\"",
        f"ocr_languages = {toml_string(settings.ocr_languages)}  # Tesseract (Linux) only, e.g. \"eng+deu\"",
        f"caption_languages = [{captions}]  # YouTube captions to prefer; else the video's own language",
        f"morning_summary = {toml_string(settings.morning_summary)}  # the summary of what came in, or \"off\"",
        f"filing = {toml_string(settings.filing)}  # when the model files the inbox each night, or \"off\"",
        "",
        "# Prefixes: a message starting with \"todo:\" (in any case) goes straight to its page, not the inbox.",
        "# page: inside the vault (.md is added); {date}, {year} and {month} make a page per day or month.",
        "# style: \"task\" (- [ ] …), \"bullet\" (- …) or \"entry\" (the time, then the text: for a journal).",
        "# Delete a line to stop using that prefix; with none, everything goes to the inbox.",
        "[prefixes]",
        *rules,
        *model_lines(settings.model),
        "",
    ])


def private_folder(folder: Path) -> Path:
    """A folder only you can open (700), made if need be; one there already is made private too."""
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    return folder


def write_private(path: Path, text: str) -> None:
    """Write a file only its owner can read (600), created that way so it's never readable even for a moment.
    Written in full under a hidden name first, then moved into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, 0o600)  # in case a umask or filesystem changed it
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def save(folder: Path, settings: Settings, token: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    write_private(folder / TOKEN_FILE, token + "\n")
    write_private(folder / CONFIG_FILE, render(settings))
