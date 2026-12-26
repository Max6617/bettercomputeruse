"""Live visual-fallback backend check: real capture and real pointer input."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bettercomputeruse import capture, win32

pytestmark = pytest.mark.live

PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
FIXTURE = ROOT / "tests" / "fixtures" / "tk_canvas.py"
INITIAL_STATE = {"status": "READY", "advance_counter": 0, "noop_hidden_counter": 0}


def _read_state(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _wait_for_state(path: Path, predicate, timeout: float = 1.0) -> dict:
    deadline = time.monotonic() + timeout
    current = None
    while time.monotonic() < deadline:
        try:
            current = _read_state(path)
        except FileNotFoundError:
            pass
        else:
            if predicate(current):
                return current
        time.sleep(0.01)
    raise AssertionError(f"fixture state did not reach the expected condition; last={current!r}")


def _stop_fixture(process: subprocess.Popen, fixture_pid: int | None) -> None:
    if process.poll() is not None:
        return
    if fixture_pid is not None:
        try:
            os.kill(fixture_pid, signal.SIGTERM)
        except OSError:
            pass
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=5)


def test_tk_canvas_capture_and_pointer_are_pixels_only(tmp_path):
    assert PYTHON.is_file(), f"missing project interpreter: {PYTHON}"
    state_path = (tmp_path / "state.json").resolve()
    title = f"BCU Tk Canvas test {uuid.uuid4().hex[:12]}"
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    process = subprocess.Popen(
        [str(PYTHON), "-u", str(FIXTURE), "--timeout", "10", "--title", title, "--state-file", str(state_path)],
        cwd=ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    fixture_pid = None
    try:
        ready_line = process.stdout.readline()
        assert ready_line.startswith("READY "), f"fixture did not print READY: {ready_line!r}"
        ready = json.loads(ready_line.removeprefix("READY "))
        fixture_pid = ready["pid"]
        hwnd = ready["hwnd"]
        assert fixture_pid != os.getpid()
        assert ready["title"] == title
        assert ready["state_file"] == str(state_path)
        assert ready["semantic_uia_app_controls"] is False
        assert "no semantic UIA app controls" in ready["accessibility_note"]
        assert ready["password_applicable"] is False
        assert ready["client_size"] == [520, 320]
        assert _read_state(state_path) == INITIAL_STATE

        info = win32.get_window_info(hwnd)
        assert info is not None
        assert (info.hwnd, info.pid, info.title) == (hwnd, fixture_pid, title)
        assert ready["window_rect"] == [info.rect.x, info.rect.y, info.rect.right, info.rect.bottom]
        assert (info.rect.w, info.rect.h) == tuple(ready["client_size"])

        for name in ("advance", "noop", "inert"):
            left, top, right, bottom = ready["hotspots"][name]
            assert info.rect.x <= left < right <= info.rect.right
            assert info.rect.y <= top < bottom <= info.rect.bottom
            assert ready["hotspot_centers"][name] == [(left + right) // 2, (top + bottom) // 2]
        status_left, status_top, status_right, status_bottom = ready["status_rect"]
        assert info.rect.x <= status_left < status_right <= info.rect.right
        assert info.rect.y <= status_top < status_bottom <= info.rect.bottom

        initial_image, initial_method = capture.capture_window(hwnd)
        colors = initial_image.getcolors(maxcolors=initial_image.width * initial_image.height + 1)
        assert initial_image.mode == "RGB"
        assert initial_image.size == (info.rect.w, info.rect.h)
        assert colors is not None and len(colors) > 1
        print(
            f"\nfixture pid={fixture_pid} hwnd={hwnd} title={title!r} "
            f"window_rect={ready['window_rect']} client_origin={ready['client_origin']}"
        )
        print(
            f"initial_capture mode={initial_image.mode} size={initial_image.size} "
            f"method={initial_method} distinct_colors={len(colors)}"
        )

        assert win32.activate_window(hwnd) is True
        assert win32.is_foreground(hwnd) is True
        baseline, baseline_method = capture.capture_window(hwnd)
        assert baseline.mode == "RGB" and baseline.size == initial_image.size

        advance_x, advance_y = ready["hotspot_centers"]["advance"]
        click_started = time.monotonic()
        win32.send_click(advance_x, advance_y, button="left", clicks=1)
        click_returned = time.monotonic()
        incremented = _wait_for_state(state_path, lambda state: state["advance_counter"] == 1)
        increment_observed_ms = round((time.monotonic() - click_returned) * 1000, 1)
        assert incremented["advance_counter"] == 1
        assert incremented["noop_hidden_counter"] == 0
        assert incremented["status"] in {"WORKING", "DONE 1"}
        if increment_observed_ms < 300:
            assert incremented["status"] == "WORKING"

        target = click_returned + 0.7
        time.sleep(max(0.0, target - time.monotonic()))
        advanced = _wait_for_state(state_path, lambda state: state["status"] == "DONE 1")
        elapsed_ms = round((time.monotonic() - click_returned) * 1000, 1)
        assert advanced == {"status": "DONE 1", "advance_counter": 1, "noop_hidden_counter": 0}
        after_advance, advance_method = capture.capture_window(hwnd)
        advance_diff = capture.pixel_diff(baseline, after_advance, threshold=24)
        assert after_advance.mode == "RGB" and after_advance.size == baseline.size
        assert advance_diff["resize_changed"] is False
        assert advance_diff["changed_pixels"] > 0
        assert advance_diff["bbox"] is not None
        x, y, width, height = advance_diff["bbox"]
        panel_left, panel_top = status_left - info.rect.x, status_top - info.rect.y
        panel_right, panel_bottom = status_right - info.rect.x, status_bottom - info.rect.y
        assert panel_left <= x and panel_top <= y
        assert x + width <= panel_right and y + height <= panel_bottom
        print(
            f"advance click=({advance_x}, {advance_y}) click_seconds={round(click_returned - click_started, 4)} "
            f"increment_observed_ms={increment_observed_ms} status_at_increment={incremented['status']!r}"
        )
        print(
            f"advanced state={advanced} at_ms={elapsed_ms} capture_method={advance_method} "
            f"changed_pixels>{24}={advance_diff['changed_pixels']} bbox={advance_diff['bbox']} "
            f"status_panel_window_rect={[panel_left, panel_top, panel_right, panel_bottom]}"
        )

        noop_x, noop_y = ready["hotspot_centers"]["noop"]
        win32.send_click(noop_x, noop_y, button="left", clicks=1)
        noop_returned = time.monotonic()
        after_noop_state = _wait_for_state(state_path, lambda state: state["noop_hidden_counter"] == 1)
        noop_observed_ms = round((time.monotonic() - noop_returned) * 1000, 1)
        assert after_noop_state == {"status": "DONE 1", "advance_counter": 1, "noop_hidden_counter": 1}
        time.sleep(0.2)
        after_noop, noop_method = capture.capture_window(hwnd)
        noop_diff = capture.pixel_diff(after_advance, after_noop, threshold=0)
        assert after_noop.mode == "RGB" and after_noop.size == after_advance.size
        assert after_noop.tobytes() == after_advance.tobytes()
        assert noop_diff["changed_pixels"] == 0
        assert noop_diff["bbox"] is None
        print(
            f"noop click=({noop_x}, {noop_y}) counter_observed_ms={noop_observed_ms} "
            f"state={after_noop_state} capture_method={noop_method}"
        )
        print(
            f"noop pixels identical={after_noop.tobytes() == after_advance.tobytes()} "
            f"changed_pixels>{0}={noop_diff['changed_pixels']} bbox={noop_diff['bbox']}"
        )
        print(
            "password_applicable=False (no password or secret control in the fixture; "
            f"state keys={sorted(after_noop_state)})"
        )

        remaining_stdout, stderr = process.communicate(timeout=15)
        assert process.returncode == 0
        assert remaining_stdout == ""
        assert stderr == ""
        assert not win32.is_window(hwnd)
        assert not state_path.exists()
        print(f"timeout cleanup exit={process.returncode} extra_stdout={remaining_stdout!r} stderr={stderr!r} hwnd_alive=False state_file_removed=True")
    finally:
        _stop_fixture(process, fixture_pid)
