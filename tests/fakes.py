"""Stand-ins for Telegram and the vault settings, so no test ever reaches the network."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from engram.config import Settings
from engram.telegram import Json, TelegramError

OWNER = 1234567
TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghij"


class FakeBot:
    """Records every call; answers like Telegram would. `updates` are handed out by getUpdates in batches."""

    def __init__(self, files: dict[str, bytes], updates: list[list[Json]]) -> None:
        self.files = files  # file_id -> content, as if someone sent them
        self.updates = updates
        self.calls: list[tuple[str, Json]] = []
        self.next_id = 100
        self.fail: dict[str, TelegramError] = {}  # method -> the error it raises

    def call(self, method: str, body: Json, timeout: float) -> Any:
        self.calls.append((method, body))
        if method in self.fail:
            raise self.fail[method]
        if method == "sendMessage":
            self.next_id += 1
            return {"message_id": self.next_id}
        if method == "getMe":
            return {"id": 123456789, "is_bot": True, "username": "my_engram_bot"}
        if method == "getUpdates":
            return self.updates.pop(0) if self.updates else []
        return True

    def download(self, file_id: str, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.files[file_id])
        return destination

    def texts(self) -> list[str]:
        return [str(body["text"]) for method, body in self.calls if method in ("sendMessage", "editMessageText")]

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]


def settings(vault: Path) -> Settings:
    return Settings(owner=OWNER, vault=vault)


def message(fields: Json, sender: int = OWNER, chat_type: str = "private", message_id: int = 7) -> Json:
    return {"message_id": message_id, "date": 1764500000, "from": {"id": sender, "is_bot": False, "first_name": "Ada"},
            "chat": {"id": sender, "type": chat_type}, **fields}


def update(update_id: int, fields: Json, sender: int = OWNER, chat_type: str = "private") -> Json:
    return {"update_id": update_id, "message": message(fields, sender, chat_type, message_id=update_id)}


class FakeModel:
    """Stands in for a filing model: hands out `answers` in turn (an exception is raised instead of returned) and
    records what it was asked. No test ever calls a real model."""

    label = "fake (test-model)"

    def __init__(self, answers: list[str | Exception]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, list[tuple[str, str]]]] = []

    def answer(self, system: str, turns: list[tuple[str, str]]) -> str:
        self.asked.append((system, list(turns)))
        reply = self.answers.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def check(self) -> str:
        return "the fake answers"


def act(op: str, page: str = "", heading: str = "", text: str = "", target: str = "", reason: str = "") -> Json:
    """One action of a filing plan, with every field the schema requires."""
    return {"op": op, "page": page, "heading": heading, "text": text, "target": target, "reason": reason}


def plan_json(*entries: tuple[str, list[Json]]) -> str:
    import json

    return json.dumps({"version": 1, "notes": [{"note": note, "actions": actions} for note, actions in entries]})
