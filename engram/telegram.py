"""A small Telegram Bot API client on the standard library: JSON calls and file downloads, by long polling.

The token sits inside every URL, so URLs are never logged or shown; errors name the method instead.
"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Protocol, TypeVar

from engram.config import private_folder

API = "https://api.telegram.org"
# Telegram's JSON is untyped data at the boundary; it's narrowed by the accessors below before Engram uses it.
Json = dict[str, Any]
# Anything a network read can throw: dropped connections, timeouts, half-read or garbled bodies.
NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError)
MAX_DOWNLOAD = 20 * 1024 * 1024  # the most Telegram lets a bot fetch
T = TypeVar("T")


class TelegramError(Exception):
    """Telegram refused a call or couldn't be reached. The message never contains the token."""

    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = code  # Telegram's HTTP status when it refused (401: bad token, 409: someone else is polling)


class Bot(Protocol):
    """What Engram needs from Telegram; tests stand in a fake for it."""

    def call(self, method: str, body: Json, timeout: float) -> object: ...

    def download(self, file_id: str, destination: Path) -> Path: ...


class Telegram:
    def __init__(self, token: str) -> None:
        self._token = token

    def __repr__(self) -> str:  # never the token, even in a traceback's locals
        return "Telegram(<token hidden>)"

    def call(self, method: str, body: Json, timeout: float) -> object:
        request = urllib.request.Request(f"{API}/bot{self._token}/{method}", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        return self._send(method, request, timeout)

    def download(self, file_id: str, destination: Path) -> Path:
        """Fetch a file someone sent (Telegram serves bots files up to 20 MB)."""
        path = field(self.call("getFile", {"file_id": file_id}, timeout=30), "file_path", str)
        private_folder(destination.parent)
        try:
            with urllib.request.urlopen(f"{API}/file/bot{self._token}/{path}", timeout=120) as response:
                data: bytes = response.read(MAX_DOWNLOAD + 1)
        except NETWORK_ERRORS as error:
            raise TelegramError(self._hidden(f"download failed: {reason(error)}")) from None
        if len(data) > MAX_DOWNLOAD:
            raise TelegramError("download failed: the file is over Telegram's 20 MB for bots")
        destination.write_bytes(data)
        return destination

    def _hidden(self, text: str) -> str:
        """Belt and braces: whatever an error says, the token never leaves in it."""
        return text.replace(self._token, "<token>")

    def _send(self, method: str, request: urllib.request.Request, timeout: float) -> object:
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                description = str(json.loads(error.read()).get("description", ""))
            except (*NETWORK_ERRORS, AttributeError):
                description = ""
            raise TelegramError(self._hidden(f"{method} refused ({error.code}): {description}"), error.code) from None
        except NETWORK_ERRORS as error:
            raise TelegramError(self._hidden(f"{method} failed: {reason(error)}")) from None
        if not isinstance(payload, dict) or not payload.get("ok"):
            raise TelegramError(f"{method} refused: {payload.get('description') if isinstance(payload, dict) else ''}")
        result: object = payload.get("result")
        return result


def field(result: object, name: str, kind: type[T]) -> T:
    """One field of an API result, checked: Telegram's JSON is untyped, Engram's code isn't."""
    value = result.get(name) if isinstance(result, dict) else None
    if not isinstance(value, kind):
        raise TelegramError(f"unexpected answer from Telegram: no {name}")
    return value


def updates_of(result: object) -> list[Json]:
    """getUpdates' list, keeping only well-formed updates."""
    if not isinstance(result, list):
        raise TelegramError("unexpected answer from Telegram: getUpdates didn't return a list")
    return [u for u in result if isinstance(u, dict) and isinstance(u.get("update_id"), int)
            and not isinstance(u.get("update_id"), bool)]


def reason(error: Exception) -> str:
    """The cause of a network error, without the URL (which holds the token)."""
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return f"{type(error).__name__}: {error}"


def explain(error: TelegramError) -> str:
    """What a refusal means for the person running Engram."""
    if error.code == 401:
        return "Telegram doesn't accept the bot token (it may have been revoked in @BotFather); run: engram setup"
    if error.code == 409:
        return ("another program is already reading this bot's messages (a second Engram, or a webhook); "
                "stop it first")
    return str(error)
