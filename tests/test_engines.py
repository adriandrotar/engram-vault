"""The engines themselves: faked where the logic is Engram's, and run for real where they're installed."""
from __future__ import annotations

import math
import os
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from engram import engines, listen, models, ocr
from engram.config import MAC
from engram.listen import Heard, ListenError, heard_from, tidy
from engram.ocr import OcrError

DATA = Path(__file__).parent / "data"


def test_whispers_json_becomes_clean_text_and_a_language() -> None:
    output = {"result": {"language": "de"}, "transcription": [{"text": " Hallo [BLANK_AUDIO]"}, {"text": " Welt."}]}
    assert heard_from(output, "auto") == Heard("Hallo Welt.", "de")
    assert heard_from({"transcription": []}, "fr") == Heard("", "fr")
    with pytest.raises(ListenError):
        heard_from(["not", "a", "dict"], "auto")
    assert tidy("  one (music)  [MUSIC] two ") == "one two"


def test_a_missing_engine_says_how_to_install_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engines, "find", lambda _key: None)
    with pytest.raises(ListenError, match="isn't installed"):
        listen.transcribe(Path("note.oga"), "auto")
    with pytest.raises(OcrError, match="isn't installed"):
        ocr.read_text(Path("shot.png"), "eng")


def test_silence_is_reported_not_saved_as_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(listen, "to_wav", lambda _a, _w: None)
    monkeypatch.setattr(shutil, "which", lambda _p: "/usr/bin/whisper-cli")
    monkeypatch.setattr(listen, "with_whisper_cpp", lambda _p, _w, _l: Heard("", ""))
    with pytest.raises(ListenError, match="couldn't hear any words"):
        listen.transcribe(tmp_path / "note.oga", "auto")


def test_whisper_cpp_is_asked_for_the_configured_language(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ran: list[list[str]] = []

    def fake_run(command: list[str], what: str) -> str:
        ran.append(command)
        out = Path(command[command.index("-of") + 1])
        out.with_suffix(".json").write_text('{"result": {"language": "hu"}, "transcription": [{"text": "Szia"}]}')
        return ""

    monkeypatch.setattr(listen, "run", fake_run)
    monkeypatch.setattr(models, "ensure", lambda _m: tmp_path)
    assert listen.with_whisper_cpp("whisper-cli", tmp_path / "note.wav", "hu") == Heard("Szia", "hu")
    assert ran[0][ran[0].index("-l") + 1] == "hu"


def test_a_failing_engine_reports_its_last_words(tmp_path: Path) -> None:
    script = tmp_path / "fails.py"
    script.write_text("import sys; print('warming up', file=sys.stderr); print('bad input', file=sys.stderr); "
                      "sys.exit(3)")
    with pytest.raises(ListenError, match="ffmpeg failed: bad input"):
        listen.run([sys.executable, str(script)], "ffmpeg")
    with pytest.raises(ListenError, match="couldn't start"):
        listen.run([str(tmp_path / "no-such-program")], "ffmpeg")


def tone(path: Path) -> None:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(44100)
        out.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 10))) for i in range(44100)))


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg isn't installed")
def test_ffmpeg_really_turns_a_recording_into_16khz_mono(tmp_path: Path) -> None:
    tone(tmp_path / "in.wav")
    listen.to_wav(tmp_path / "in.wav", tmp_path / "out.wav")
    with wave.open(str(tmp_path / "out.wav"), "rb") as made:
        assert (made.getframerate(), made.getnchannels(), made.getsampwidth()) == (16000, 1, 2)


@pytest.mark.skipif(MAC or shutil.which("tesseract") is None, reason="Tesseract is the engine on Linux")
def test_tesseract_really_reads_a_screenshot() -> None:
    text = ocr.read_text(DATA / "screenshot.png", "eng")
    assert "Meeting moved to Friday" in text and "quarterly report" in text


@pytest.mark.skipif(not MAC or not engines.has_module("Vision"), reason="Apple Vision exists only on a Mac")
def test_apple_vision_really_reads_a_screenshot() -> None:
    text = ocr.read_text(DATA / "screenshot.png", "eng")
    assert "Meeting moved to Friday" in text and "quarterly report" in text


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract isn't installed")
def test_tesseract_names_a_missing_language() -> None:
    program = shutil.which("tesseract")
    assert program is not None
    with pytest.raises(OcrError, match="missing a language"):
        ocr.with_tesseract(program, DATA / "screenshot.png", "xyz")


@pytest.mark.skipif(not os.environ.get("ENGRAM_TEST_SPEECH") or not MAC or shutil.which("say") is None,
                    reason="downloads the speech model: set ENGRAM_TEST_SPEECH=1 (on a Mac) to run it")
def test_whisper_really_transcribes_a_spoken_note(tmp_path: Path) -> None:
    spoken = tmp_path / "note.aiff"
    subprocess.run(["say", "-o", str(spoken), "Remember to buy milk and bread tomorrow."], check=True)
    heard = listen.transcribe(spoken, "auto")
    assert "milk" in heard.text.lower() and heard.language == "en"
