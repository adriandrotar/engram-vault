"""Voice notes to text, on this computer: ffmpeg turns Telegram's audio into plain 16 kHz sound, and Whisper's
multilingual model writes out what was said.

On a Mac, whisper.cpp from Homebrew runs Whisper on the GPU. On Linux, where stable releases don't package it,
faster-whisper (from pip) runs the same model on the CPU. If `whisper-cli` is on the PATH, it is used anywhere.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

from engram import engines, models

TIMEOUT_S = 15 * 60  # beyond this an engine is taken as stuck
log = logging.getLogger("engram")


class ListenError(Exception):
    """The note couldn't be transcribed; the message says why in plain words."""


@dataclass(frozen=True)
class Heard:
    text: str
    language: str  # as Whisper names it ("en", "de", …); "" when it didn't say


def run(command: list[str], what: str) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace", check=False,
                                timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ListenError(f"{what} took over {TIMEOUT_S // 60} minutes") from None
    except OSError as error:
        raise ListenError(f"{what} couldn't start ({error.strerror})") from None
    if result.returncode != 0:
        last = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise ListenError(f"{what} failed: {last[:160]}")
    return result.stdout


def tidy(text: str) -> str:
    """Whisper's text in one clean paragraph, without the "[BLANK_AUDIO]"-style markers it adds for silence."""
    without_markers = re.sub(r"\[[A-Z_ ]+\]|\((?:[a-z ]+)\)", " ", text)
    return " ".join(without_markers.split())


def to_wav(audio: Path, wav: Path) -> None:
    try:
        ffmpeg = engines.need("ffmpeg")
    except engines.EngineMissingError as error:
        raise ListenError(str(error)) from None
    run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(audio), "-vn", "-ar", "16000",
         "-ac", "1", str(wav)], "ffmpeg")


def with_whisper_cpp(program: str, wav: Path, language: str) -> Heard:
    model = models.MODELS["whisper-cpp"]
    weights = models.ensure(model) / model.files[0].name
    out = wav.with_name("heard")
    run([program, "-m", str(weights), "-f", str(wav), "-l", language, "-oj", "-of", str(out), "-np"], "whisper")
    try:
        loaded = json.loads(out.with_suffix(".json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        raise ListenError("whisper's output wasn't readable") from None
    return heard_from(loaded, language)


def heard_from(whisper_json: object, language: str) -> Heard:
    """whisper.cpp's JSON output -> the words, and the language it heard."""
    if not isinstance(whisper_json, dict):
        raise ListenError("whisper's output wasn't readable")
    items = whisper_json.get("transcription")
    words = [str(item.get("text") or "") for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    result = whisper_json.get("result")
    found = str(result.get("language") or "") if isinstance(result, dict) else ""
    return Heard(tidy(" ".join(words)), found or ("" if language == "auto" else language))


def with_faster_whisper(wav: Path, language: str) -> Heard:
    import numpy as np
    from faster_whisper import WhisperModel

    folder = models.ensure(models.MODELS["faster-whisper"])
    with wave.open(str(wav), "rb") as sound:  # 16-bit mono at 16 kHz, as ffmpeg was asked to write it
        samples = np.frombuffer(sound.readframes(sound.getnframes()), dtype="<i2").astype(np.float32) / 32768
    model = WhisperModel(str(folder), device="cpu", compute_type="int8")
    pieces, info = model.transcribe(samples, language=None if language == "auto" else language, vad_filter=True,
                                    condition_on_previous_text=False)
    return Heard(tidy(" ".join(piece.text for piece in pieces)), str(info.language or ""))


def transcribe(audio: Path, language: str) -> Heard:
    """What's said in a voice note. `language` "auto": Whisper works it out."""
    with tempfile.TemporaryDirectory() as folder:
        wav = Path(folder) / "note.wav"
        to_wav(audio, wav)
        try:
            if program := shutil.which("whisper-cli"):
                heard = with_whisper_cpp(program, wav, language)
            else:
                engines.need("speech")
                heard = with_faster_whisper(wav, language)
        except (engines.EngineMissingError, models.ModelError) as error:
            raise ListenError(str(error)) from None
    if not heard.text:
        raise ListenError("I couldn't hear any words in it")
    return heard
