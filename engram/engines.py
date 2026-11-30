"""The programs Engram hands the heavy work to, how to find each one, and how to install it.

Engram never bundles these: each comes from the system's package manager (Homebrew on a Mac, apt on Linux) or
from pip, so it is kept up to date like everything else there. `engram doctor` lists what's missing and the line
that installs it. Engram keeps running without any of them: a capture that needs a missing engine is still saved,
with a note saying what was missing.
"""
from __future__ import annotations

import importlib.util
import shutil
from dataclasses import dataclass

from engram.config import MAC


class EngineMissingError(Exception):
    """An engine isn't installed; the message says how to install it."""


@dataclass(frozen=True)
class Engine:
    key: str
    name: str  # as people know it
    does: str  # what Engram uses it for, in a few words
    programs: tuple[str, ...] = ()  # any of these on the PATH will do, in order of preference
    module: str = ""  # or a Python package that does the job
    brew: str = ""  # the Homebrew package
    apt: str = ""  # the Debian/Ubuntu/Raspberry Pi OS package
    pip: str = ""  # else what pip installs it with

    def install(self) -> str:
        if MAC and self.brew:
            return f"brew install {self.brew}"
        if not MAC and self.apt:
            return f"sudo apt install {self.apt}"
        return f"pip install {self.pip}"


# What each engine is depends on the system: whisper.cpp runs on a Mac's GPU from Homebrew but has no package on
# stable Linux releases, where faster-whisper (from pip) runs the same model; Apple's Vision reads text on a Mac.
ENGINES = {engine.key: engine for engine in (
    Engine("ffmpeg", "FFmpeg", "reading voice notes and audio files", ("ffmpeg",), brew="ffmpeg", apt="ffmpeg"),
    Engine("speech", "whisper.cpp", "recordings to text", ("whisper-cli",), brew="whisper-cpp")
    if MAC else Engine("speech", "faster-whisper", "recordings to text", ("whisper-cli",), module="faster_whisper",
                       pip="faster-whisper"),
    Engine("ocr", "Apple Vision", "text in images", module="Vision", pip="pyobjc-framework-Vision")
    if MAC else Engine("ocr", "Tesseract", "text in images", ("tesseract",), apt="tesseract-ocr"),
    Engine("youtube", "yt-dlp", "YouTube titles and captions", module="yt_dlp", pip="yt-dlp"),
    Engine("articles", "trafilatura", "an article's readable text", module="trafilatura", pip="trafilatura"),
)}


def has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def find(key: str) -> str | None:
    """Where an engine is: its program's full path, "python: module", or None when it isn't installed."""
    engine = ENGINES[key]
    for program in engine.programs:
        if found := shutil.which(program):
            return found
    if engine.module and has_module(engine.module):
        return f"python: {engine.module}"
    return None


def need(key: str) -> str:
    """Where an engine is, or EngineMissingError saying how to install it."""
    found = find(key)
    if found is None:
        engine = ENGINES[key]
        raise EngineMissingError(f"{engine.name} isn't installed ({engine.install()})")
    return found
