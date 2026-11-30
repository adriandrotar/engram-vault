from __future__ import annotations

import io
import json
import stat
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from engram import telegram
from engram.telegram import Telegram, TelegramError, explain, field, updates_of
from tests.fakes import TOKEN

SECRET = TOKEN.split(":")[1]


class Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int = -1) -> bytes:
        return self.body


@pytest.mark.parametrize("failure", [ConnectionResetError("reset by peer"), TimeoutError("slow"),
                                     json.JSONDecodeError("garbled", "", 0),
                                     urllib.error.URLError(f"https://api.telegram.org/bot{TOKEN}/x unreachable")])
def test_any_network_failure_becomes_a_telegram_error_without_the_token(
        failure: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> Response:
        raise failure

    monkeypatch.setattr(urllib.request, "urlopen", broken)
    with pytest.raises(TelegramError) as caught:
        Telegram(TOKEN).call("getUpdates", {}, timeout=1)
    assert SECRET not in str(caught.value)
    assert SECRET not in repr(Telegram(TOKEN))


def test_a_refusal_keeps_telegrams_reason_and_code(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_args: object, **_kwargs: object) -> Response:
        raise urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}/getMe", 401, "Unauthorized",
                                     None, io.BytesIO(b'{"ok": false, "description": "Unauthorized"}'))  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    with pytest.raises(TelegramError) as caught:
        Telegram(TOKEN).call("getMe", {}, timeout=1)
    assert caught.value.code == 401 and "Unauthorized" in str(caught.value) and SECRET not in str(caught.value)
    assert "revoked" in explain(caught.value)
    assert "already reading" in explain(TelegramError("getUpdates refused (409): Conflict", 409))


def test_a_half_read_body_becomes_a_telegram_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: Response(b'{"ok": tr'))
    with pytest.raises(TelegramError):
        Telegram(TOKEN).call("getUpdates", {}, timeout=1)


def test_a_call_sends_json_and_returns_the_result(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[urllib.request.Request] = []

    def answer(request: urllib.request.Request, timeout: float) -> Response:
        sent.append(request)
        return Response(b'{"ok": true, "result": {"message_id": 5}}')

    monkeypatch.setattr(urllib.request, "urlopen", answer)
    assert Telegram(TOKEN).call("sendMessage", {"chat_id": 1, "text": "hi"}, timeout=1) == {"message_id": 5}
    assert sent[0].full_url.endswith("/sendMessage") and isinstance(sent[0].data, bytes)
    assert json.loads(sent[0].data) == {"chat_id": 1, "text": "hi"}


def test_downloads_are_fetched_and_capped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def answer(request: urllib.request.Request | str, timeout: float) -> Response:
        if isinstance(request, urllib.request.Request):
            return Response(b'{"ok": true, "result": {"file_path": "voice/file_1.oga"}}')
        return Response(b"opus-bytes")

    monkeypatch.setattr(urllib.request, "urlopen", answer)
    saved = Telegram(TOKEN).download("f1", tmp_path / "in" / "note.oga")
    assert saved.read_bytes() == b"opus-bytes" and stat.S_IMODE(saved.parent.stat().st_mode) == 0o700
    monkeypatch.setattr(telegram, "MAX_DOWNLOAD", 3)
    with pytest.raises(TelegramError, match="20 MB"):
        Telegram(TOKEN).download("f1", tmp_path / "in" / "big.oga")


def test_results_are_checked_before_use() -> None:
    assert field({"message_id": 5}, "message_id", int) == 5
    with pytest.raises(TelegramError):
        field({"message_id": "5"}, "message_id", int)
    assert updates_of([{"update_id": 1}, "junk", {"no": "id"}, {"update_id": True}]) == [{"update_id": 1}]
    with pytest.raises(TelegramError):
        updates_of({"not": "a list"})
