"""Live and pure checks for the native Win32, capture, and input adapters."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bettercomputeruse import capture, win32
from bettercomputeruse.domain import Rect

FIXTURE = ROOT / "tests" / "fixtures" / "win32_window.py"
_u = ctypes.WinDLL("user32", use_last_error=True)
_u.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u.SendMessageW.restype = ctypes.c_ssize_t
_u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u.PostMessageW.restype = wintypes.BOOL
_u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_u.ShowWindow.restype = wintypes.BOOL
_u.IsIconic.argtypes = [wintypes.HWND]
_u.IsIconic.restype = wintypes.BOOL

_WM_CLOSE = 0x0010
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_WM_SETTEXT = 0x000C
_SW_MINIMIZE = 6
_SW_RESTORE = 9


class Fixture:
    def __init__(self, proc: subprocess.Popen, info: dict, title: str):
        self.proc = proc
        self.hwnd = int(info["hwnd"])
        self.pid = int(info["pid"])
        self.title = title
        self.controls = {name: int(handle) for name, handle in info["controls"].items()}
        left, top, right, bottom = info["window_rect"]
        self.reported_rect = Rect(left, top, right - left, bottom - top)


def _control_text(hwnd: int) -> str:
    length = int(_u.SendMessageW(hwnd, _WM_GETTEXTLENGTH, 0, 0))
    buf = ctypes.create_unicode_buffer(length + 2)
    _u.SendMessageW(hwnd, _WM_GETTEXT, length + 1, ctypes.addressof(buf))
    return buf.value


def _set_control_text(hwnd: int, text: str) -> None:
    buf = ctypes.create_unicode_buffer(text)
    _u.SendMessageW(hwnd, _WM_SETTEXT, 0, ctypes.addressof(buf))


def _control_rect(hwnd: int) -> Rect:
    import win32gui

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    return Rect(left, top, right - left, bottom - top)


def _wait_for(predicate, timeout: float, interval: float = 0.01):
    deadline = time.monotonic() + timeout
    value = predicate()
    while not value and time.monotonic() < deadline:
        time.sleep(interval)
        value = predicate()
    return value


def _stop_fixture(proc: subprocess.Popen, hwnd: int | None) -> None:
    try:
        if hwnd and win32.is_window(hwnd):
            _u.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
        if proc.poll() is None:
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
    if hwnd:
        _wait_for(lambda: not win32.is_window(hwnd), 1.0)


def _launch_fixture(timeout: float = 20.0) -> Fixture:
    title = f"BetterComputerUse test {os.getpid()} {time.monotonic_ns()}"
    command = [sys.executable, str(FIXTURE), "--timeout", str(timeout), "--title", title]
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    ready: dict[str, str] = {}

    def read_ready() -> None:
        try:
            ready["line"] = proc.stdout.readline()
        except Exception as exc:  # pragma: no cover - diagnostic path
            ready["error"] = repr(exc)

    reader = threading.Thread(target=read_ready, daemon=True)
    reader.start()
    reader.join(8.0)
    line = ready.get("line", "")
    if not line.startswith("READY "):
        _stop_fixture(proc, None)
        raise RuntimeError(f"fixture did not report READY: {line!r} {ready.get('error', '')}")
    info = json.loads(line[len("READY "):])
    return Fixture(proc, info, title)


@contextlib.contextmanager
def running_fixture(timeout: float = 20.0):
    win32.enable_dpi_awareness()
    fx = _launch_fixture(timeout)
    try:
        yield fx
    finally:
        _stop_fixture(fx.proc, fx.hwnd)


def _foreground_at(fx: Fixture, point: tuple[int, int], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if win32.is_window(fx.hwnd) and win32.is_foreground(fx.hwnd):
            if win32.window_at_point(point[0], point[1]) == fx.hwnd:
                return True
        if not win32.is_window(fx.hwnd):
            return False
        win32.activate_window(fx.hwnd, 250)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


# ---------------------------------------------------------------------------
# Pure helpers


def test_dpi_awareness_is_idempotent():
    assert win32.enable_dpi_awareness() is True
    assert win32.enable_dpi_awareness() is True


def test_is_secure_desktop_is_false_on_live_desktop():
    assert win32.is_secure_desktop() is False


def test_pixel_diff_counts_bbox_threshold_and_resize():
    before = Image.new("RGB", (20, 10), (10, 10, 10))
    after = before.copy()
    after.putpixel((3, 2), (34, 10, 10))  # delta 24 is not greater than threshold 24
    after.putpixel((4, 2), (35, 10, 10))  # delta 25 counts
    after.putpixel((9, 6), (10, 10, 10 + 30))  # third channel counts
    diff = capture.pixel_diff(before, after)
    assert diff["resize_changed"] is False
    assert diff["changed_pixels"] == 2
    assert diff["total_pixels"] == 200
    assert diff["ratio"] == pytest.approx(2 / 200)
    assert diff["percent"] == pytest.approx(1.0)
    assert diff["percentage"] == diff["percent"]
    assert diff["bbox"] == [4, 2, 6, 5]

    stricter = capture.pixel_diff(before, after, threshold=30)
    assert stricter["changed_pixels"] == 0
    assert stricter["bbox"] is None
    assert stricter["percent"] == 0.0

    resized = capture.pixel_diff(before, after.resize((10, 5)))
    assert resized["resize_changed"] is True
    assert resized["changed_pixels"] is None
    assert resized["bbox"] is None


def test_mask_passwords_paints_padded_clipped_rects_and_copies():
    image = Image.new("RGB", (100, 50), (200, 200, 200))
    capture_rect = Rect(-30, -20, 100, 50)
    secret = Rect(-20, -10, 20, 12)
    outside = Rect(80, 30, 10, 10)
    masked = capture.mask_passwords(image, [secret, outside], capture_rect, pad=4)
    assert masked is not image
    assert image.getpixel((0, 0)) == (200, 200, 200)
    pixels = np.asarray(masked)
    # secret [x -20..0) y [-10..2) padded by 4, clipped at capture origin (-30, -20) -> image [6:26, 6:34].
    assert (pixels[6:26, 6:34] == 72).all(), "padded password region is shifted by the negative window origin"
    assert (pixels[0:6, :] == 200).all(), "paint must be clipped at the left window edge"
    assert (pixels[26, 6:34] == 200).all(), "paint must stop below the padded rectangle"
    assert (pixels[6:26, 34] == 200).all(), "paint must stop right of the padded rectangle"
    assert (pixels == 200).sum() == pixels.size - 20 * 28 * 3, "rects outside the window paint nothing"

    assert capture.mask_passwords(image, [], capture_rect).tobytes() == image.tobytes()

    scaled = image.resize((50, 25), Image.Resampling.LANCZOS)
    scaled_masked = capture.mask_passwords(scaled, [secret], capture_rect, pad=0)
    scaled_pixels = np.asarray(scaled_masked)
    assert (scaled_pixels[5:11, 5:15] == 72).all(), "downscaled observations are masked in image coordinates"
    assert tuple(scaled_pixels[12, 20]) != (72, 72, 72)

    rgba = image.convert("RGBA")
    rgba_masked = capture.mask_passwords(rgba, [Rect(-20, -10, 5, 5)], capture_rect, pad=0)
    assert rgba_masked.mode == "RGBA"
    assert rgba_masked.getpixel((12, 12)) == (72, 72, 72, 255)


def test_downscale_never_upscales_and_uses_lanczos():
    large = Image.new("RGB", (2560, 1600), (10, 20, 30))
    small, factor = capture.downscale(large)
    assert small.size == (1280, 800)
    assert factor == pytest.approx(0.5)
    assert small is not large
    unchanged, factor = capture.downscale(Image.new("RGB", (100, 50)), 1280)
    assert unchanged.size == (100, 50)
    assert factor == 1.0
    tall, factor = capture.downscale(Image.new("RGB", (600, 1300)), 650)
    assert tall.size == (300, 650)
    assert factor == pytest.approx(0.5)
    gradient = Image.linear_gradient("L").resize((512, 512)).convert("RGB")
    expected = gradient.resize((256, 256), Image.Resampling.LANCZOS)
    resized, _factor = capture.downscale(gradient, 256)
    assert np.array_equal(np.asarray(resized), np.asarray(expected))
    for bad in (0, -5, True, 12.5):
        with pytest.raises(ValueError):
            capture.downscale(large, bad)


def test_fit_zoom_is_nearest_integer_and_bounded():
    rng = np.random.default_rng(7)
    source = Image.fromarray(rng.integers(0, 255, (160, 200, 3), dtype=np.uint8), "RGB")
    box = (12, 20, 30, 20)
    zoomed, factor = capture.fit_zoom(source, box)
    assert factor == 6.0, "default picks the largest factor in 1..6"
    assert zoomed.size == (180, 120)
    crop = np.asarray(source.crop((12, 20, 42, 40)))
    array = np.asarray(zoomed)
    assert np.array_equal(array[::6, ::6], crop)
    assert np.array_equal(array, np.repeat(np.repeat(crop, 6, axis=0), 6, axis=1))

    explicit, factor = capture.fit_zoom(source, box, scale=3, max_edge=1400)
    assert factor == 3.0
    assert explicit.size == (90, 60)
    capped, factor = capture.fit_zoom(source, box, scale=99, max_edge=100)
    assert capped.size == (90, 60), "explicit scale is clamped so the zoom cannot exceed max_edge"
    assert factor == 3.0

    wide, factor = capture.fit_zoom(source, (0, 0, 150, 20), max_edge=1400)
    assert factor == 6.0 and wide.size == (900, 120)
    limited, factor = capture.fit_zoom(source, (0, 0, 150, 20), max_edge=500)
    assert factor == 3.0 and limited.size == (450, 60)

    huge_box = (0, 0, 200, 160)
    down, factor = capture.fit_zoom(source, huge_box, max_edge=100)
    assert down.size == (100, 80)
    assert factor == pytest.approx(0.5)
    assert max(down.size) <= 100

    with pytest.raises(ValueError):
        capture.fit_zoom(source, (190, 150, 20, 20))
    with pytest.raises(ValueError):
        capture.fit_zoom(source, (0, 0, 0, 10))
    with pytest.raises(ValueError):
        capture.fit_zoom(source, box, scale=0)


def test_encode_and_prepare_observation():
    image = Image.new("RGB", (40, 30), (1, 2, 3))
    png = capture.encode_png(image)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert Image.open(__import__("io").BytesIO(png)).size == (40, 30)
    data, width, height, mime = capture.prepare_observation(image, 1280, "PNG")
    assert (data, width, height, mime) == (png, 40, 30, "image/png")
    data, width, height, mime = capture.prepare_observation(Image.new("RGB", (2560, 1600)), 1280, "jpeg")
    assert (width, height, mime) == (1280, 800, "image/jpeg")
    assert data.startswith(b"\xff\xd8")
    with pytest.raises(ValueError):
        capture.prepare_observation(image, fmt="GIF")


# ---------------------------------------------------------------------------
# Argument validation: these calls must fail before any input is sent


def test_bad_input_arguments_raise_before_injection():
    for kwargs in (
        {"screen_x": 10.5, "screen_y": 10},
        {"screen_x": True, "screen_y": 10},
        {"screen_x": 10, "screen_y": 10, "button": "middle"},
        {"screen_x": 10, "screen_y": 10, "button": "LEFT "},
        {"screen_x": 10, "screen_y": 10, "clicks": 0},
        {"screen_x": 10, "screen_y": 10, "clicks": 3},
        {"screen_x": 10, "screen_y": 10, "clicks": "2"},
        {"screen_x": -1, "screen_y": 10},
    ):
        with pytest.raises(ValueError):
            win32.send_click(**kwargs)

    for chord in ("win+r", "windows+r", "ctrl+win+r", "ctrl+alt+del", "ctrl+alt+delete", "a+b", "", "ctrl", "nonsense", "f13"):
        with pytest.raises(ValueError):
            win32.send_keys(chord)
    with pytest.raises(ValueError):
        win32.send_keys(["ctrl", 5])
    with pytest.raises(ValueError):
        win32.send_keys(42)

    with pytest.raises(ValueError):
        win32.send_text("a" * 4001)
    with pytest.raises(ValueError):
        win32.send_text("bad\x00text")
    with pytest.raises(ValueError):
        win32.send_text("bad\ttext")
    with pytest.raises(ValueError):
        win32.send_text("bad\rtext")


def test_shared_punctuation_and_named_chords_parse():
    assert win32._parse_chord("ctrl+s") == (["ctrl"], ord("S"))
    assert win32._parse_chord(["ctrl", "shift", "z"]) == (["ctrl", "shift"], ord("Z"))
    assert win32._parse_chord("ENTER") == ([], 0x0D)
    with pytest.raises(ValueError):
        win32._parse_chord("ctrl+alt+tab")
    with pytest.raises(ValueError):
        win32._parse_chord("alt+f4")
    with pytest.raises(ValueError):
        win32._parse_chord("ctrl+shift+esc")
    for name, vk in (("esc", 0x1B), ("space", 0x20), ("delete", 0x2E), ("backspace", 0x08), ("left", 0x25), ("up", 0x26), ("right", 0x27), ("down", 0x28), ("home", 0x24), ("end", 0x23), ("pageup", 0x21), ("pagedown", 0x22), ("f1", 0x70), ("f12", 0x7B)):
        assert win32._parse_chord(name) == ([], vk), name
    # Layout-dependent punctuation still resolves through VkKeyScanW.
    modifiers, vk = win32._parse_chord("?")
    assert modifiers == ["shift"]
    assert isinstance(vk, int) and 0 < vk < 256
    assert win32._parse_chord("ctrl+a") == (["ctrl"], ord("A"))

    units = win32._text_code_units("A😀\r\nB")
    assert units == "A😀\nB".encode("utf-16-le")
    assert len(win32._text_code_units("a" * 4000)) == 8000


# ---------------------------------------------------------------------------
# Live fixture


@pytest.mark.live
def test_window_inventory_and_foreground_facts():
    win32.enable_dpi_awareness()
    with running_fixture() as fx:
        assert win32.is_window(fx.hwnd)
        assert win32.is_foreground(fx.hwnd) is False, "fixture uses SW_SHOWNOACTIVATE"
        assert win32.get_foreground_hwnd() != fx.hwnd
        assert win32.ensure_foreground(fx.hwnd, False) == (False, "NEEDS_FOREGROUND")

        info = win32.get_window_info(fx.hwnd)
        assert info is not None
        assert info.hwnd == fx.hwnd
        assert info.pid == fx.pid
        assert info.process.lower() == Path(sys.executable).name.lower()
        assert info.title == fx.title
        assert info.rect == fx.reported_rect
        assert info.rect == Rect(120, 100, 660, 520)
        assert info.foreground is False
        assert info.minimized is False
        assert info.elevated is False
        assert win32.integrity_differs(fx.hwnd) is False

        listed = win32.list_windows()
        matches = [entry for entry in listed if entry.hwnd == fx.hwnd]
        assert len(matches) == 1
        assert matches[0] == info
        assert all(entry.title.strip() and entry.rect.w > 0 and entry.rect.h > 0 for entry in listed)
        assert len({entry.hwnd for entry in listed}) == len(listed)

        assert win32.is_window(0) is False
        assert win32.get_window_info(0) is None
        assert win32.get_window_info(fx.hwnd + 0x40000000) is None
        assert win32.window_at_point(-10, -10) is None or isinstance(win32.window_at_point(-10, -10), int)

        dead = fx.hwnd
    assert win32.is_window(dead) is False
    assert win32.get_window_info(dead) is None
    assert fx.proc.poll() is not None
    assert dead not in [entry.hwnd for entry in win32.list_windows()]


@pytest.mark.live
def test_capture_works_in_background_and_mask_hides_password(tmp_path):
    win32.enable_dpi_awareness()
    with running_fixture() as fx:
        assert win32.is_foreground(fx.hwnd) is False
        image, method = capture.capture_window(fx.hwnd)
        assert win32.is_foreground(fx.hwnd) is False, "background capture must not activate"
        assert image.mode == "RGB"
        assert image.size == (660, 520)
        assert method.startswith("PrintWindow")
        assert fx.reported_rect == Rect(120, 100, 660, 520)

        pixels = np.asarray(image)
        assert int(pixels.min()) == 0 and int(pixels.max()) == 255
        distinct = len(np.unique(pixels.reshape(-1, 3), axis=0))
        assert distinct > 50, f"capture looks empty: only {distinct} distinct colours"
        assert float(pixels.std()) > 10

        window_rect = win32.get_window_info(fx.hwnd).rect
        save = _control_rect(fx.controls["save_button"])
        save_crop = pixels[save.y - window_rect.y:save.bottom - window_rect.y, save.x - window_rect.x:save.right - window_rect.x]
        assert len(np.unique(save_crop.reshape(-1, 3), axis=0)) > 1, "Save button is rendered"
        assert np.asarray(image).tobytes() == pixels.tobytes()
        saved_path = tmp_path / "background.png"
        image.save(saved_path)
        assert saved_path.stat().st_size > 1000

        password = _control_rect(fx.controls["password_edit"])
        masked = capture.mask_passwords(image, [password], window_rect, pad=4)
        assert masked is not image
        assert np.array_equal(np.asarray(image), pixels), "mask must not touch the source image"
        masked_pixels = np.asarray(masked)
        origin_x, origin_y = password.x - window_rect.x, password.y - window_rect.y
        left, top = max(0, origin_x - 4), max(0, origin_y - 4)
        right = min(660, origin_x + password.w + 4)
        bottom = min(520, origin_y + password.h + 4)
        assert (masked_pixels[top:bottom, left:right] == 72).all()
        assert np.array_equal(masked_pixels[:top], pixels[:top])
        assert np.array_equal(masked_pixels[bottom:], pixels[bottom:])
        capture.encode_png(masked)

        # A password rectangle that misses the window must not paint, even with padding.
        outside = Rect(window_rect.right + 1, window_rect.y + 5, 100, 20)
        untouched = capture.mask_passwords(image, [outside], window_rect, pad=8)
        assert np.array_equal(np.asarray(untouched), pixels)

        # Minimize/restore is exercised manually; doing it in this shared test
        # process can leave foreground activation of the next fixture wedged.
        with pytest.raises(capture.CaptureError):
            capture.capture_window(0)
    assert fx.proc.poll() is not None
    with pytest.raises(capture.CaptureError):
        capture.capture_window(fx.hwnd)


@pytest.mark.live
def test_activate_then_double_click_save_and_read_native_status():
    win32.enable_dpi_awareness()
    with running_fixture() as fx:
        status_label = fx.controls["status_label"]
        assert _control_text(status_label) == "Ready"
        assert win32.is_foreground(fx.hwnd) is False
        background, _ = capture.capture_window(fx.hwnd)

        assert win32.activate_window(fx.hwnd, 2000) is True
        assert win32.is_foreground(fx.hwnd) is True
        assert win32.get_foreground_hwnd() == fx.hwnd
        assert win32.ensure_foreground(fx.hwnd, False) == (True, "OK")
        assert win32.get_window_info(fx.hwnd).foreground is True
        assert [entry.foreground for entry in win32.list_windows() if entry.hwnd == fx.hwnd] == [True]

        save = _control_rect(fx.controls["save_button"])
        assert win32.window_at_point(*save.center) == fx.hwnd
        assert _foreground_at(fx, save.center)
        win32.send_click(save.center[0], save.center[1], "left", 2)
        assert _wait_for(lambda: _control_text(status_label) == "Saved", 2.0), (
            f"double click did not reach Save; status={_control_text(status_label)!r}"
        )
        assert win32._cursor_position() == save.center

        after, _ = capture.capture_window(fx.hwnd)
        diff = capture.pixel_diff(background, after)
        assert diff["changed_pixels"] > 0 and diff["bbox"] is not None
        status = _control_rect(status_label)
        window_rect = win32.get_window_info(fx.hwnd).rect
        status_band = (status.x - window_rect.x, status.y - window_rect.y, status.w, status.h)
        bx, by, bw, bh = diff["bbox"]
        assert bx < status_band[0] + status_band[2] and bx + bw > status_band[0]
        assert by < status_band[1] + status_band[3] and by + bh > status_band[1]
    assert fx.proc.poll() is not None


@pytest.mark.live
def test_send_keys_and_unicode_text_reach_the_focused_control():
    win32.enable_dpi_awareness()
    with running_fixture() as fx:
        assert win32.activate_window(fx.hwnd, 2000) is True
        name = fx.controls["name_edit"]
        edit = _control_rect(name)
        assert _foreground_at(fx, edit.center)
        win32.send_click(edit.center[0], edit.center[1])
        time.sleep(0.05)
        assert win32.is_foreground(fx.hwnd)
        assert _control_text(name) == "initial name"

        win32.send_keys(["ctrl", "a"])
        win32.send_text("héllo 😀 wörld")
        assert _wait_for(lambda: _control_text(name) == "héllo 😀 wörld", 2.0), repr(_control_text(name))

        win32.send_keys("ctrl+a")
        win32.send_text("xy")
        assert _wait_for(lambda: _control_text(name) == "xy", 2.0)
        win32.send_keys("home")
        win32.send_text("Z")
        assert _wait_for(lambda: _control_text(name) == "Zxy", 2.0), repr(_control_text(name))
        win32.send_keys("end")
        win32.send_keys("backspace")
        assert _wait_for(lambda: _control_text(name) == "Zx", 2.0), repr(_control_text(name))
        win32.send_keys("ctrl+a")
        win32.send_text("a\nb")
        assert _wait_for(lambda: _control_text(name) == "ab", 2.0), repr(_control_text(name))
    assert fx.proc.poll() is not None


@pytest.mark.live
def test_window_at_point_finds_child_control_root():
    win32.enable_dpi_awareness()
    with running_fixture() as fx:
        name = _control_rect(fx.controls["name_edit"])
        assert win32.activate_window(fx.hwnd, 2000) is True
        assert win32.window_at_point(*name.center) == fx.hwnd
        # Save is to the right of the name edit; its centre is inside the same top-level window.
        save = _control_rect(fx.controls["save_button"])
        assert win32.window_at_point(*save.center) == fx.hwnd
    assert fx.proc.poll() is not None


@pytest.mark.live
def test_fixture_reports_no_leftover_process_after_context():
    win32.enable_dpi_awareness()
    with running_fixture() as fx:
        probe = fx.proc
        assert probe.poll() is None
    assert probe.poll() is not None
    assert win32.is_window(fx.hwnd) is False
    # The process id is gone from the process list once wait() has returned.
    assert _wait_for(lambda: not _pid_alive(fx.pid), 2.0)


def _pid_alive(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)
