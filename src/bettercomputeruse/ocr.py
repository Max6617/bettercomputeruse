"""Optional Windows OCR for in-memory PIL images.

OCR output is untrusted and can be wrong. Treat it as a hint for locating or
corroborating visible text, never as proof of what a screen shows. Callers
must exclude password fields before capturing or passing an image.
"""

from __future__ import annotations

import io
import threading
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

MAX_LINES = 200


@dataclass(slots=True)
class OcrResult:
    """Bounded OCR output. Word boxes are ``[x, y, w, h]`` in input-image pixels.

    ``text`` joins the returned lines with newlines. When ``error`` is set,
    ``lines`` is empty and ``text`` is empty.
    """

    lines: list[dict] = field(default_factory=list)
    text: str = ""
    error: str | None = None

    def as_dict(self) -> dict:
        return {"lines": self.lines, "text": self.text, "error": self.error}


_lock = threading.RLock()
_engine: Any = None
_engine_loaded = False


def _create_engine() -> Any:
    from winrt.windows.media.ocr import OcrEngine

    try:
        engine = OcrEngine.try_create_from_user_profile_languages()
    except Exception:
        engine = None
    if engine is not None:
        return engine
    for language in OcrEngine.available_recognizer_languages:
        try:
            engine = OcrEngine.try_create_from_language(language)
        except Exception:
            continue
        if engine is not None:
            return engine
    return None


def _get_engine() -> Any:
    global _engine, _engine_loaded

    with _lock:
        if not _engine_loaded:
            engine = _create_engine()
            _engine = engine
            _engine_loaded = True
        return _engine


def available() -> bool:
    """Return whether a Windows OCR recognizer can be created."""
    try:
        return _get_engine() is not None
    except Exception:
        return False


def engine_language() -> str | None:
    """Return the recognizer's BCP-47 language tag, or None if unavailable."""
    try:
        engine = _get_engine()
        if engine is None:
            return None
        tag = engine.recognizer_language.language_tag
        return str(tag) if tag else None
    except Exception:
        return None


def _png_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG")
    return buffer.getvalue()


def _box(rect: Any, width: int, height: int) -> list[int]:
    x0 = min(max(int(round(rect.x)), 0), width)
    y0 = min(max(int(round(rect.y)), 0), height)
    x1 = min(max(int(round(rect.x + rect.width)), x0), width)
    y1 = min(max(int(round(rect.y + rect.height)), y0), height)
    return [x0, y0, x1 - x0, y1 - y0]


def _collect(raw: Any, width: int, height: int) -> OcrResult:
    lines: list[dict] = []
    for line in raw.lines:
        if len(lines) >= MAX_LINES:
            break
        words = [
            {"text": str(word.text), "box": _box(word.bounding_rect, width, height)}
            for word in line.words
        ]
        lines.append({"text": str(line.text), "words": words})
    return OcrResult(lines=lines, text="\n".join(line["text"] for line in lines))


def _recognize_png(engine: Any, png: bytes) -> OcrResult:
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    stream = InMemoryRandomAccessStream()
    bitmap = None
    try:
        writer = DataWriter(stream.get_output_stream_at(0))
        try:
            writer.write_bytes(png)
            writer.store_async().get()
            writer.flush_async().get()
        finally:
            writer.detach_stream()
            writer.close()
        stream.seek(0)
        decoder = BitmapDecoder.create_async(stream).get()
        bitmap = decoder.get_software_bitmap_async().get()
    finally:
        stream.close()

    try:
        raw = engine.recognize_async(bitmap).get()
        return _collect(raw, bitmap.pixel_width, bitmap.pixel_height)
    finally:
        bitmap.close()


def _error_text(exc: BaseException) -> str:
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def recognize_image(image: Image.Image) -> OcrResult:
    """OCR a PIL image on Windows. Failures are reported, not raised.

    The output is untrusted hints only, never proof. Callers must not pass
    images of password fields. Boxes are in pixels of the input image.
    """
    with _lock:
        try:
            engine = _get_engine()
        except Exception as exc:
            return OcrResult(error=f"OCR unavailable: {_error_text(exc)}")
        if engine is None:
            return OcrResult(error="OCR unavailable: no Windows OCR recognizer is installed.")
        try:
            return _recognize_png(engine, _png_bytes(image))
        except Exception as exc:
            return OcrResult(error=f"OCR failed: {_error_text(exc)}")
