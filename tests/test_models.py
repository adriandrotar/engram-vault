from __future__ import annotations

import hashlib
import io
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from engram import models
from engram.models import Model, ModelError, ModelFile, ensure, ready

CONTENT = {"https://models.example/a.bin": b"weights" * 100, "https://models.example/b.json": b'{"x": 1}'}


def model(broken: bool) -> Model:
    files = tuple(ModelFile(url.rsplit("/", 1)[1], url, hashlib.sha256(data).hexdigest() if not broken else "0" * 64,
                            len(data)) for url, data in CONTENT.items())
    return Model("test", "a test model", "test-model", files)


class Response(io.BytesIO):
    def __init__(self, data: bytes, status: int) -> None:
        super().__init__(data)
        self.status = status


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[urllib.request.Request]:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))
    asked: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> Response:
        asked.append(request)
        data = CONTENT[request.full_url]
        start = int(request.get_header("Range", "bytes=0-").split("=")[1].rstrip("-"))
        return Response(data[start:], 206 if start else 200)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return asked


def test_a_model_is_downloaded_once_and_checked(server: list[urllib.request.Request], tmp_path: Path) -> None:
    folder = ensure(model(broken=False))
    assert (folder / "a.bin").read_bytes() == CONTENT["https://models.example/a.bin"] and ready(model(False))
    assert folder == tmp_path / "cache" / "models" / "test-model"
    ensure(model(broken=False))
    assert len(server) == 2  # the second time, nothing is fetched


def test_a_download_that_doesnt_match_is_thrown_away(server: list[urllib.request.Request], tmp_path: Path) -> None:
    with pytest.raises(ModelError, match="checksum"):
        ensure(model(broken=True))
    assert not ready(model(broken=True))
    assert not list((tmp_path / "cache" / "models").rglob("*.part"))


def test_a_stopped_download_carries_on_where_it_stopped(server: list[urllib.request.Request], tmp_path: Path) -> None:
    working = tmp_path / "cache" / "models" / ".test-model.downloading"
    working.mkdir(parents=True)
    (working / "a.bin.part").write_bytes(CONTENT["https://models.example/a.bin"][:100])
    ensure(model(broken=False))
    assert server[0].get_header("Range") == "bytes=100-"


def test_an_unreachable_server_says_it_will_resume(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ENGRAM_CACHE", str(tmp_path / "cache"))

    def offline(*_args: object, **_kwargs: object) -> Response:
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(urllib.request, "urlopen", offline)
    with pytest.raises(ModelError, match="carries on"):
        ensure(model(broken=False))


def test_the_pinned_models_are_multilingual_and_pinned() -> None:
    for pinned in models.MODELS.values():
        assert "multilingual" in pinned.name
        for item in pinned.files:
            assert len(item.sha256) == 64 and "/resolve/main/" not in item.url and ".en" not in item.name
