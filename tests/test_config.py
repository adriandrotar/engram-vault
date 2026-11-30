import stat
import tomllib
from pathlib import Path

import pytest

from engram import config
from engram.config import ConfigError, Settings
from tests.fakes import OWNER, TOKEN


def test_settings_and_token_round_trip_and_the_token_is_private(tmp_path: Path) -> None:
    folder = tmp_path / "engram"
    settings = Settings(owner=OWNER, vault=tmp_path / "My Notes", inbox="Inbox/Telegram",
                        caption_languages=("en", "de"))
    config.save(folder, settings, TOKEN)
    assert config.load(folder) == settings and config.load_token(folder) == TOKEN
    assert stat.S_IMODE((folder / "token").stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert TOKEN not in (folder / "config.toml").read_text()
    assert not list(folder.glob(".*.tmp"))


def test_odd_characters_in_paths_stay_valid_toml(tmp_path: Path) -> None:
    settings = Settings(owner=OWNER, vault=Path('/notes/"quoted"\\back\tslash'))
    config.save(tmp_path, settings, TOKEN)
    assert tomllib.loads((tmp_path / "config.toml").read_text())["vault"] == str(settings.vault)
    assert config.load(tmp_path).vault == settings.vault


def test_a_missing_setup_says_how_to_fix_it(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="engram setup"):
        config.load(tmp_path)
    with pytest.raises(ConfigError, match="engram setup"):
        config.load_token(tmp_path)


@pytest.mark.parametrize(("text", "complaint"), [
    ('vault = "/v"', "owner"),
    ('owner = "me"\nvault = "/v"', "owner"),
    ("owner = true\nvault = \"/v\"", "owner"),
    ("owner = 5", "vault"),
    ('owner = 5\nvault = "/v"\ninbox = "../outside"', "inbox"),
    ('owner = 5\nvault = "/v"\nsources = "/etc"', "sources"),
    ('owner = 5\nvault = "/v"\nlink_style = "html"', "link_style"),
    ('owner = 5\nvault = "/v"\ncaption_languages = "en"', "caption_languages"),
    ("owner = = 5", "TOML"),
])
def test_wrong_settings_name_the_setting(tmp_path: Path, text: str, complaint: str) -> None:
    (tmp_path / "config.toml").write_text(text)
    with pytest.raises(ConfigError, match=complaint):
        config.load(tmp_path)


def test_defaults_fill_in_what_the_file_leaves_out(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('owner = 5\nvault = "~/notes"\n')
    loaded = config.load(tmp_path)
    assert loaded.inbox == "inbox" and loaded.link_style == "wikilink" and loaded.voice_language == "auto"
    assert loaded.vault == Path.home() / "notes"


def test_tokens_are_recognised() -> None:
    assert config.looks_like_token(TOKEN)
    assert not config.looks_like_token("hello") and not config.looks_like_token("123:short")
    assert not config.looks_like_token("abc:AAFakeTokenForTestsOnly_abcdefghij")


def test_a_broken_token_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "token").write_text("not a token\n")
    with pytest.raises(ConfigError, match="BotFather"):
        config.load_token(tmp_path)


def test_folders_follow_the_system_and_can_be_moved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ENGRAM_CONFIG_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "k"))
    assert config.config_dir() == tmp_path / "c" and config.cache_dir() == tmp_path / "k"
    monkeypatch.delenv("ENGRAM_CONFIG_DIR")
    monkeypatch.setattr(config, "MAC", False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert config.config_dir() == tmp_path / "xdg" / "engram"
    monkeypatch.setattr(config, "MAC", True)
    assert config.config_dir() == Path.home() / "Library" / "Application Support" / "engram"


def test_a_vault_that_isnt_there_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="doesn't exist"):
        config.check_vault(Settings(owner=1, vault=tmp_path / "nowhere"))


MODELS = [
    config.FilingModel("claude", "claude-opus-5-5"),
    config.FilingModel("openai", "some-model", "https://openrouter.ai/api/v1"),
    config.FilingModel("ollama", "llama3.2", "http://localhost:11434"),
]


@pytest.mark.parametrize("model", MODELS)
def test_the_filing_model_and_time_round_trip(tmp_path: Path, model: config.FilingModel) -> None:
    settings = Settings(owner=OWNER, vault=tmp_path, filing="03:00", model=model)
    config.save(tmp_path / "c", settings, TOKEN)
    assert config.load(tmp_path / "c") == settings


def test_without_a_model_the_config_shows_how_to_add_one(tmp_path: Path) -> None:
    config.save(tmp_path, Settings(owner=OWNER, vault=tmp_path), TOKEN)
    text = (tmp_path / "config.toml").read_text()
    assert '# [model]' in text and 'filing = "off"' in text and config.load(tmp_path).model is None


def model_config(tmp_path: Path, table: str, extra: str = "") -> Path:
    (tmp_path / "config.toml").write_text(f'owner = {OWNER}\nvault = "/notes"\n{extra}\n[model]\n{table}\n')
    return tmp_path


def test_claude_needs_only_its_provider(tmp_path: Path) -> None:
    loaded = config.load(model_config(tmp_path, 'provider = "claude"'))
    assert loaded.model == config.FilingModel("claude", "claude-opus-5-5") and loaded.filing == "off"
    ollama = config.load(model_config(tmp_path, 'provider = "ollama"\nname = "qwen2.5:7b"'))
    assert ollama.model == config.FilingModel("ollama", "qwen2.5:7b", "http://localhost:11434")


@pytest.mark.parametrize(("table", "extra", "complaint"), [
    ('provider = "gemini"', "", "provider in \\[model\\]"),
    ('provider = "ollama"', "", "name in \\[model\\]"),
    ('provider = "openai"\nname = "two words"', "", "name in \\[model\\]"),
    ('provider = "claude"\nkey = "sk-secret"', "", "has key, which Engram doesn't know"),
    ('provider = "claude"\nurl = "https://x"', "", "Claude takes no url"),
    ('provider = "ollama"\nname = "m"\nurl = "file:///etc/passwd"', "", "must be an address"),
    ('provider = "ollama"\nname = "m"\nurl = "http://user:pw@host"', "", "must be an address"),
    ('provider = "ollama"\nname = "m"\nurl = "http://host/?q=1"', "", "must be an address"),
    ('provider = "claude"', 'filing = "3am"', "filing must be a time"),
])
def test_a_wrong_model_setting_is_named(tmp_path: Path, table: str, extra: str, complaint: str) -> None:
    with pytest.raises(ConfigError, match=complaint):
        config.load(model_config(tmp_path, table, extra))


def test_the_api_key_is_private_and_the_environment_comes_first(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    assert config.load_api_key(tmp_path) is None
    config.save_api_key(tmp_path / "c", "sk-test-1234")
    assert config.load_api_key(tmp_path / "c") == "sk-test-1234"
    assert stat.S_IMODE((tmp_path / "c" / config.KEY_FILE).stat().st_mode) == 0o600
    monkeypatch.setenv(config.KEY_ENV, " sk-from-env ")
    assert config.load_api_key(tmp_path / "c") == "sk-from-env"
    config.save_api_key(tmp_path / "c", None)
    assert not (tmp_path / "c" / config.KEY_FILE).exists()
