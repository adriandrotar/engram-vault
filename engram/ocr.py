"""Text in an image (a screenshot, a photo of a page), read on this computer.

On a Mac, Apple's Vision does it: the engine behind Live Text, which recognises the language by itself. Elsewhere,
Tesseract does, in the languages the config names (`ocr_languages`, "eng" by default; others install as
tesseract-ocr-<code>).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from engram import engines
from engram.config import MAC

TIMEOUT_S = 120


class OcrError(Exception):
    """The image's text couldn't be read; the message says why."""


def with_vision(image: Path) -> str:
    import Foundation
    import Vision

    handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(
        Foundation.NSURL.fileURLWithPath_(str(image)), None)
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setUsesLanguageCorrection_(True)
    if hasattr(request, "setAutomaticallyDetectsLanguage_"):  # macOS 13 and later
        request.setAutomaticallyDetectsLanguage_(True)
    ok, error = handler.performRequests_error_([request], None)
    if not ok:
        raise OcrError(f"Vision couldn't read the image: {error.localizedDescription() if error else 'unknown'}")
    lines: list[str] = []
    for observation in request.results() or []:
        candidates = observation.topCandidates_(1)
        if candidates:
            lines.append(str(candidates[0].string()))
    return "\n".join(lines)


def with_tesseract(program: str, image: Path, languages: str) -> str:
    try:
        result = subprocess.run([program, str(image), "-", "-l", languages], capture_output=True, text=True,
                                errors="replace", check=False, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise OcrError(f"Tesseract took over {TIMEOUT_S} seconds") from None
    except OSError as error:
        raise OcrError(f"Tesseract couldn't start ({error.strerror})") from None
    if result.returncode != 0:
        if "Failed loading language" in result.stderr:
            raise OcrError(f"Tesseract is missing a language in {languages!r} (sudo apt install tesseract-ocr-<code>)")
        last = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise OcrError(f"Tesseract failed: {last[:160]}")
    return "\n".join(line.rstrip() for line in result.stdout.splitlines() if line.strip())


def read_text(image: Path, languages: str) -> str:
    """The image's text, line by line in reading order; "" when there is none."""
    try:
        found = engines.need("ocr")
    except engines.EngineMissingError as error:
        raise OcrError(str(error)) from None
    return with_vision(image) if MAC else with_tesseract(found, image, languages)
