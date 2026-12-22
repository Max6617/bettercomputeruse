"""OCR tests use generated images only; no real screen is captured."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw, ImageFont

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bettercomputeruse import ocr
from bettercomputeruse.ocr import OcrResult

TEXT = "Save report 42"


def _font(size: int):
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
        path = fonts_dir / name
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size=size)


def _text_image() -> Image.Image:
    image = Image.new("RGB", (900, 220), "white")
    ImageDraw.Draw(image).text((30, 60), TEXT, fill="black", font=_font(64))
    return image


def _use_engine_factory(monkeypatch: pytest.MonkeyPatch, factory: Any) -> None:
    monkeypatch.setattr(ocr, "_engine", None)
    monkeypatch.setattr(ocr, "_engine_loaded", False)
    monkeypatch.setattr(ocr, "_create_engine", factory)


def test_availability_accessors_agree():
    if ocr.available():
        language = ocr.engine_language()
        assert isinstance(language, str) and language
    else:
        assert ocr.engine_language() is None


def test_generated_text_image_recognizes_or_reports_error():
    # Wording depends on the installed recognizer, so only the contract is asserted.
    image = _text_image()
    result = ocr.recognize_image(image)
    assert isinstance(result, OcrResult)
    if result.error is not None:
        assert isinstance(result.error, str) and result.error
        assert result.lines == []
        assert result.text == ""
        return
    assert result.lines
    assert isinstance(result.text, str)
    assert result.text == "\n".join(line["text"] for line in result.lines)
    assert len(result.lines) <= ocr.MAX_LINES
    for line in result.lines:
        assert isinstance(line["text"], str)
        assert line["words"]
        for word in line["words"]:
            assert isinstance(word["text"], str) and word["text"]
            box = word["box"]
            assert len(box) == 4 and all(type(value) is int for value in box)
            x, y, w, h = box
            assert w > 0 and h > 0
            assert 0 <= x and 0 <= y and x + w <= image.width and y + h <= image.height


def test_empty_image_yields_no_text_or_reports_error():
    result = ocr.recognize_image(Image.new("RGB", (320, 120), "white"))
    assert isinstance(result, OcrResult)
    if result.error is not None:
        assert isinstance(result.error, str) and result.error
    assert result.lines == []
    assert result.text == ""


def _raw_line(index: int) -> Any:
    return SimpleNamespace(
        text=f"line {index}",
        words=[
            SimpleNamespace(
                text="word",
                bounding_rect=SimpleNamespace(x=4.4, y=6.4, width=20.2, height=8.4),
            )
        ],
    )


def test_lines_are_capped_and_boxes_are_pixel_integers():
    raw = SimpleNamespace(lines=[_raw_line(index) for index in range(ocr.MAX_LINES + 25)])
    result = ocr._collect(raw, 100, 40)
    assert result.error is None
    assert len(result.lines) == 200
    assert result.text == "\n".join(f"line {index}" for index in range(200))
    assert result.lines[0] == {
        "text": "line 0",
        "words": [{"text": "word", "box": [4, 6, 21, 9]}],
    }


def test_unavailable_winrt_reports_error(monkeypatch: pytest.MonkeyPatch):
    def missing_winrt():
        raise ImportError("winrt is not installed")

    _use_engine_factory(monkeypatch, missing_winrt)
    assert ocr.available() is False
    assert ocr.engine_language() is None
    result = ocr.recognize_image(Image.new("RGB", (32, 16), "white"))
    assert result.lines == []
    assert result.text == ""
    assert result.error is not None
    assert "OCR unavailable" in result.error


def test_missing_recognizer_reports_error(monkeypatch: pytest.MonkeyPatch):
    _use_engine_factory(monkeypatch, lambda: None)
    assert ocr.available() is False
    assert ocr.engine_language() is None
    result = ocr.recognize_image(Image.new("RGB", (32, 16), "white"))
    assert result.lines == []
    assert result.text == ""
    assert result.error is not None
    assert "OCR unavailable" in result.error


def test_recognition_failure_reports_error(monkeypatch: pytest.MonkeyPatch):
    _use_engine_factory(monkeypatch, object)

    def fail(engine: Any, png: bytes) -> OcrResult:
        raise RuntimeError("synthetic recognition failure")

    monkeypatch.setattr(ocr, "_recognize_png", fail)
    result = ocr.recognize_image(Image.new("RGB", (32, 16), "white"))
    assert result.lines == []
    assert result.text == ""
    assert result.error is not None
    assert "OCR failed" in result.error
    assert "RuntimeError" in result.error
