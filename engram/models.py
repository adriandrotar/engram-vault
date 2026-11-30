"""The speech model voice notes need: downloaded once, the first time it's needed, and checked before use.

Every file has a pinned SHA-256 and comes from a pinned revision, so a changed or damaged download is refused,
never run. A download that stops halfway resumes where it stopped. Models live in Engram's cache folder.

The model is Whisper *small*, multilingual: it hears some ninety languages and runs comfortably on a Raspberry Pi.
whisper.cpp (a Mac) reads one ggml file; faster-whisper (Linux) reads a CTranslate2 folder of four files.
"""
from __future__ import annotations

import hashlib
import http.client
import logging
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from engram.config import cache_dir

CHUNK = 1 << 20
TIMEOUT_S = 60  # per read: a stalled connection fails instead of hanging
log = logging.getLogger("engram")


class ModelError(Exception):
    """The model couldn't be downloaded or didn't match its checksum; the message says what to do."""


@dataclass(frozen=True)
class ModelFile:
    name: str
    url: str
    sha256: str
    size: int  # bytes, as published


@dataclass(frozen=True)
class Model:
    key: str
    name: str  # as the person reads it
    folder: str  # its folder in the cache
    files: tuple[ModelFile, ...]

    def megabytes(self) -> int:
        return round(sum(f.size for f in self.files) / 1_000_000)


GGML = "https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/"
CT2 = "https://huggingface.co/Systran/faster-whisper-small/resolve/536b0662742c02347bc0e980a01041f333bce120/"
MODELS = {model.key: model for model in (
    Model("whisper-cpp", "Whisper small (multilingual) for whisper.cpp", "whisper-small-ggml", (
        ModelFile("ggml-small-q5_1.bin", GGML + "ggml-small-q5_1.bin",
                  "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb", 190085487),)),
    Model("faster-whisper", "Whisper small (multilingual) for faster-whisper", "whisper-small-ct2", (
        ModelFile("model.bin", CT2 + "model.bin",
                  "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671", 483546902),
        ModelFile("config.json", CT2 + "config.json",
                  "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828", 2370),
        ModelFile("tokenizer.json", CT2 + "tokenizer.json",
                  "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab", 2203239),
        ModelFile("vocabulary.txt", CT2 + "vocabulary.txt",
                  "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913", 459861),
    )),
)}


def path_of(model: Model) -> Path:
    return cache_dir() / "models" / model.folder


def ready(model: Model) -> bool:
    return path_of(model).is_dir()


def ensure(model: Model) -> Path:
    """The model's folder, downloaded and checked first if this is the first time it's needed.

    Files gather in a hidden folder and it is renamed into place only when every file has matched its checksum,
    so a half-downloaded model never looks ready."""
    target = path_of(model)
    if target.is_dir():
        return target
    working = target.with_name(f".{target.name}.downloading")
    working.mkdir(parents=True, exist_ok=True)
    log.info("downloading %s (%d MB, the first time only)", model.name, model.megabytes())
    for item in model.files:
        done = working / item.name
        if done.exists() and digest(done) == item.sha256:
            continue  # finished by an earlier attempt
        part = working / f"{item.name}.part"
        try:
            fetch(item.url, part)
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
            why = getattr(error, "reason", None) or getattr(error, "strerror", None) or type(error).__name__
            raise ModelError(f"couldn't download {model.name} ({why}); it carries on where it stopped next time") \
                from None
        if digest(part) != item.sha256:
            part.unlink()
            raise ModelError(f"{model.name} ({item.name}) didn't match its known checksum, so it was thrown away")
        part.replace(done)
    working.rename(target)
    return target


def fetch(url: str, part: Path) -> None:
    """Download into `part`, carrying on from whatever an earlier attempt left there."""
    have = part.stat().st_size if part.exists() else 0
    request = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
    try:
        response = urllib.request.urlopen(request, timeout=TIMEOUT_S)
    except urllib.error.HTTPError as error:
        if error.code != 416:  # 416: the earlier attempt already has every byte
            raise
        return
    with response:
        resumed = have > 0 and response.status == 206  # else the server ignored the range: start over
        with part.open("ab" if resumed else "wb") as out:
            shutil.copyfileobj(response, out, CHUNK)


def digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as data:
        while chunk := data.read(CHUNK):
            sha.update(chunk)
    return sha.hexdigest()
