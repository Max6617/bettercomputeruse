"""Window pixels through PrintWindow, with masking and view-size helpers."""

from __future__ import annotations

import ctypes
import io
import operator
from collections.abc import Iterable
from ctypes import wintypes

import numpy as np
import win32gui
import win32ui
from PIL import Image, ImageDraw

from . import win32 as _win32
from .domain import Rect

__all__ = [
    "CaptureError",
    "capture_window",
    "mask_passwords",
    "pixel_diff",
    "encode_png",
    "downscale",
    "fit_zoom",
    "prepare_observation",
]

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
_user32.PrintWindow.restype = wintypes.BOOL

_PW_RENDERFULLCONTENT = 2
_MASK_COLOR = (72, 72, 72)
_LANCZOS = Image.Resampling.LANCZOS
_NEAREST = Image.Resampling.NEAREST


class CaptureError(RuntimeError):
    """The window could not be captured with real content."""


def _same_size(rect: Rect, size: tuple[int, int]) -> bool:
    return (rect.w, rect.h) == (size[0], size[1]) and rect.w > 0 and rect.h > 0


def _is_uniform(image: Image.Image) -> bool:
    if image.width == 0 or image.height == 0:
        return True
    arr = np.asarray(image)
    return bool(arr.min() == arr.max())


def _print_window(hwnd: int, rect: Rect, flag: int) -> tuple[bool, Image.Image | None]:
    """One PrintWindow pass. Every GDI object and DC is released before returning."""
    width, height = rect.w, rect.h
    screen_dc = win32gui.GetDC(0)
    if not screen_dc:
        raise CaptureError("GetDC(0) returned no screen DC")
    source_dc = None
    memory_dc = None
    bitmap = None
    old_bitmap = None
    bits = None
    ok = False
    try:
        source_dc = win32ui.CreateDCFromHandle(screen_dc)
        memory_dc = source_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(source_dc, width, height)
        old_bitmap = memory_dc.SelectObject(bitmap)
        ok = bool(_user32.PrintWindow(hwnd, memory_dc.GetSafeHdc(), flag))
        if ok:
            bits = bitmap.GetBitmapBits(True)
    finally:
        if memory_dc is not None and old_bitmap is not None:
            try:
                memory_dc.SelectObject(old_bitmap)
            except Exception:
                pass
        if bitmap is not None:
            try:
                win32gui.DeleteObject(bitmap.GetHandle())
            except Exception:
                pass
        if memory_dc is not None:
            try:
                memory_dc.DeleteDC()
            except Exception:
                pass
        if source_dc is not None:
            try:
                source_dc.DeleteDC()
            except Exception:
                pass
        try:
            win32gui.ReleaseDC(0, screen_dc)
        except Exception:
            pass
    if not ok or bits is None:
        return False, None
    try:
        image = Image.frombuffer("RGB", (width, height), bits, "raw", "BGRX", 0, 1).copy()
    except Exception as exc:
        raise CaptureError(f"could not decode the PrintWindow bitmap: {exc}") from exc
    if image.size != (width, height):
        raise CaptureError(
            f"PrintWindow produced {image.width}x{image.height} pixels for a {width}x{height} window"
        )
    return True, image


def _fresh_rect(hwnd: int) -> Rect:
    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    except Exception as exc:
        if not _win32.is_window(hwnd):
            raise CaptureError(f"window {hwnd} is no longer valid") from exc
        raise CaptureError(f"could not read the rectangle of window {hwnd}: {exc}") from exc
    if right - left <= 0 or bottom - top <= 0:
        raise CaptureError(f"window {hwnd} has an empty rectangle")
    return Rect(left, top, right - left, bottom - top)


def capture_window(hwnd: int) -> tuple[Image.Image, str]:
    """Capture a window with PrintWindow, falling back to flag 2 for full content."""
    try:
        hwnd = operator.index(hwnd)
    except TypeError:
        raise CaptureError(f"invalid window handle {hwnd!r}") from None
    _win32.enable_dpi_awareness()
    if not _win32.is_window(hwnd):
        raise CaptureError(f"window {hwnd} is not a live window")
    last_problem = "no attempt was made"
    for _attempt in range(2):
        if not _win32.is_window(hwnd):
            raise CaptureError(f"window {hwnd} closed during capture")
        if win32gui.IsIconic(hwnd):
            raise CaptureError(f"window {hwnd} is minimized; PrintWindow cannot supply its content")
        rect = _fresh_rect(hwnd)
        notes: list[str] = []
        retry = False
        for flag, method in ((0, "PrintWindow"), (_PW_RENDERFULLCONTENT, "PrintWindow(2)")):
            try:
                ok, image = _print_window(hwnd, rect, flag)
            except CaptureError as exc:
                notes.append(f"flag {flag}: {exc}")
                continue
            except Exception as exc:
                notes.append(f"flag {flag}: {type(exc).__name__}: {exc}")
                continue
            if not ok:
                notes.append(f"flag {flag}: PrintWindow returned 0")
                continue
            if image is None or not _same_size(rect, image.size):
                notes.append(f"flag {flag}: captured size does not match GetWindowRect")
                continue
            if _is_uniform(image):
                notes.append(f"flag {flag}: uniform blank bitmap")
                continue
            try:
                after = _fresh_rect(hwnd)
            except CaptureError:
                raise CaptureError(f"window {hwnd} closed during capture") from None
            if after != rect:
                last_problem = "window geometry changed during capture"
                retry = True
                break
            return image, method
        if retry:
            continue
        last_problem = "; ".join(notes) or "PrintWindow produced no content"
        break
    raise CaptureError(f"could not capture window {hwnd}: {last_problem}")


def mask_passwords(
    image: Image.Image, password_rects: Iterable[Rect], capture_rect: Rect, pad: int = 4
) -> Image.Image:
    """Return a copy with every password rectangle that meets the window painted opaque."""
    pad = operator.index(pad)
    if pad < 0:
        raise ValueError("pad must be non-negative")
    if capture_rect.w <= 0 or capture_rect.h <= 0:
        raise ValueError("capture_rect must have a positive size")
    if image.width <= 0 or image.height <= 0:
        raise ValueError("image must have a positive size")
    out = image.copy()
    if out.mode not in ("RGB", "RGBA"):
        out = out.convert("RGB")
    fill = _MASK_COLOR + ((255,) if out.mode == "RGBA" else ())
    draw = ImageDraw.Draw(out)
    width, height = out.size
    rect = capture_rect
    for password in password_rects:
        if (
            password.x >= rect.right
            or password.right <= rect.x
            or password.y >= rect.bottom
            or password.bottom <= rect.y
        ):
            continue
        left = max(password.x - pad, rect.x)
        top = max(password.y - pad, rect.y)
        right = min(password.right + pad, rect.right)
        bottom = min(password.bottom + pad, rect.bottom)
        if right <= left or bottom <= top:
            continue
        px0 = max(0, ((left - rect.x) * width) // rect.w)
        py0 = max(0, ((top - rect.y) * height) // rect.h)
        px1 = min(width, ((right - rect.x) * width + rect.w - 1) // rect.w)
        py1 = min(height, ((bottom - rect.y) * height + rect.h - 1) // rect.h)
        if px1 > px0 and py1 > py0:
            draw.rectangle([px0, py0, px1 - 1, py1 - 1], fill=fill)
    return out


def pixel_diff(before: Image.Image, after: Image.Image, threshold: int = 24) -> dict:
    """Count pixels whose largest RGB channel delta exceeds the threshold."""
    if before.size != after.size:
        return {
            "resize_changed": True,
            "before_size": [before.width, before.height],
            "after_size": [after.width, after.height],
            "changed_pixels": None,
            "total_pixels": None,
            "ratio": None,
            "percent": None,
            "percentage": None,
            "bbox": None,
        }
    threshold = operator.index(threshold) if not isinstance(threshold, float) else threshold
    if threshold < 0:
        raise ValueError("threshold must be non-negative")
    a = np.asarray(before.convert("RGB"), dtype=np.int16)
    b = np.asarray(after.convert("RGB"), dtype=np.int16)
    changed_mask = np.abs(a - b).max(axis=2) > threshold
    changed = int(changed_mask.sum())
    total = int(changed_mask.size)
    ratio = (changed / total) if total else 0.0
    percent = ratio * 100.0
    bbox: list[int] | None = None
    if changed:
        rows = np.flatnonzero(changed_mask.any(axis=1))
        cols = np.flatnonzero(changed_mask.any(axis=0))
        x0, x1 = int(cols[0]), int(cols[-1]) + 1
        y0, y1 = int(rows[0]), int(rows[-1]) + 1
        bbox = [x0, y0, x1 - x0, y1 - y0]
    return {
        "resize_changed": False,
        "changed_pixels": changed,
        "total_pixels": total,
        "ratio": ratio,
        "percent": percent,
        "percentage": percent,
        "bbox": bbox,
    }


def encode_png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _positive_edge(max_edge: int) -> int:
    try:
        edge = operator.index(max_edge)
    except TypeError:
        raise ValueError("max_edge must be a positive integer") from None
    if isinstance(max_edge, bool) or edge < 1:
        raise ValueError("max_edge must be a positive integer")
    return edge


def downscale(image: Image.Image, max_edge: int = 1280) -> tuple[Image.Image, float]:
    """Shrink so the longest edge is max_edge; never enlarge. Factor is applied/original."""
    edge = _positive_edge(max_edge)
    width, height = image.size
    longest = max(width, height)
    if longest <= 0:
        raise ValueError("image has no pixels")
    if longest <= edge:
        return image.copy(), 1.0
    factor = edge / longest
    if width >= height:
        new_size = (edge, max(1, round(height * factor)))
    else:
        new_size = (max(1, round(width * factor)), edge)
    resized = image.resize(new_size, _LANCZOS)
    return resized, factor


def _box_values(box) -> tuple[int, int, int, int]:
    if all(hasattr(box, name) for name in ("x", "y", "w", "h")):
        values = (box.x, box.y, box.w, box.h)
    else:
        try:
            values = tuple(box)
        except TypeError:
            raise ValueError("box must be (x, y, w, h)") from None
    if len(values) != 4:
        raise ValueError("box must be (x, y, w, h)")
    result: list[int] = []
    for value in values:
        if isinstance(value, bool):
            raise ValueError("box values must be integers")
        try:
            result.append(operator.index(value))
        except TypeError:
            raise ValueError("box values must be integers") from None
    return result[0], result[1], result[2], result[3]


def fit_zoom(
    image: Image.Image, box: tuple[int, int, int, int], scale: int | None = None, max_edge: int = 1400
) -> tuple[Image.Image, float]:
    """Crop a native box and upscale it by a whole factor without exceeding max_edge."""
    edge = _positive_edge(max_edge)
    x, y, width, height = _box_values(box)
    if width <= 0 or height <= 0:
        raise ValueError("box width and height must be positive")
    if x < 0 or y < 0 or x + width > image.width or y + height > image.height:
        raise ValueError(
            f"box ({x}, {y}, {width}, {height}) lies outside the {image.width}x{image.height} image"
        )
    if scale is not None:
        if isinstance(scale, bool):
            raise ValueError("scale must be a positive integer or None")
        try:
            scale = operator.index(scale)
        except TypeError:
            raise ValueError("scale must be a positive integer or None") from None
        if scale < 1:
            raise ValueError("scale must be a positive integer or None")
    crop = image.crop((x, y, x + width, y + height))
    longest = max(width, height)
    if longest > edge:
        factor = edge / longest
        if width >= height:
            size = (edge, max(1, round(height * factor)))
        else:
            size = (max(1, round(width * factor)), edge)
        return crop.resize(size, _LANCZOS), factor
    max_fit = max(1, edge // longest)
    chosen = min(6, max_fit) if scale is None else min(scale, max_fit)
    if chosen <= 1:
        return crop, 1.0
    return crop.resize((width * chosen, height * chosen), _NEAREST), float(chosen)


def prepare_observation(
    image: Image.Image, max_edge: int = 1280, fmt: str = "PNG"
) -> tuple[bytes, int, int, str]:
    """Downscale and encode an image, returning bytes, width, height, and MIME type."""
    if not isinstance(fmt, str):
        raise ValueError("fmt must be 'PNG' or 'JPEG'")
    key = fmt.strip().lower()
    if key in ("png", "image/png"):
        kind = "PNG"
    elif key in ("jpg", "jpeg", "image/jpg", "image/jpeg"):
        kind = "JPEG"
    else:
        raise ValueError("fmt must be 'PNG' or 'JPEG'")
    resized, _factor = downscale(image, max_edge)
    if kind == "PNG":
        return encode_png(resized), resized.width, resized.height, "image/png"
    if resized.mode not in ("RGB", "L"):
        resized = resized.convert("RGB")
    buffer = io.BytesIO()
    resized.save(buffer, format="JPEG", quality=85)
    return buffer.getvalue(), resized.width, resized.height, "image/jpeg"
