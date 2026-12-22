"""Live Engine behavior against one spawned native Win32 fixture at a time."""

from __future__ import annotations

import ctypes
import io
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from ctypes import wintypes
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bettercomputeruse.domain import HarnessError, View
from bettercomputeruse.engine import Engine

FIXTURE = ROOT / "tests" / "fixtures" / "win32_window.py"
FIXTURE_TIMEOUT = 15.0
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SERIAL = threading.Lock()

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL
_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.IsWindow.restype = wintypes.BOOL
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL

_WM_CLOSE = 0x0010
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_BM_GETCHECK = 0x00F0


@dataclass(slots=True)
class LiveSession:
    proc: subprocess.Popen[str]
    hwnd: int
    pid: int
    title: str
    controls: dict[str, int]
    token: str
    engine: Engine
    dispatches: list[tuple[tuple, dict]]


def _control_text(hwnd: int) -> str:
    length = int(_user32.SendMessageW(hwnd, _WM_GETTEXTLENGTH, 0, 0))
    buffer = ctypes.create_unicode_buffer(length + 2)
    _user32.SendMessageW(hwnd, _WM_GETTEXT, length + 1, ctypes.addressof(buffer))
    return buffer.value


def _control_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    assert _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def _control_center(session: LiveSession, name: str) -> tuple[int, int]:
    x, y, w, h = _control_rect(session.controls[name])
    return x + w // 2, y + h // 2


def _stop_fixture(proc: subprocess.Popen[str], hwnd: int | None) -> None:
    try:
        if hwnd and _user32.IsWindow(hwnd):
            _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
        if proc.poll() is None:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _launch_fixture(timeout: float) -> tuple[subprocess.Popen[str], dict, str]:
    title = f"BCU engine live {os.getpid()} {time.monotonic_ns()}"
    proc = subprocess.Popen(
        [sys.executable, str(FIXTURE), "--timeout", str(timeout), "--title", title],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    ready: dict[str, str] = {}

    def read_ready() -> None:
        try:
            ready["line"] = proc.stdout.readline() if proc.stdout is not None else ""
        except Exception as exc:
            ready["error"] = repr(exc)

    reader = threading.Thread(target=read_ready, daemon=True)
    reader.start()
    reader.join(8.0)
    line = ready.get("line", "")
    if not line.startswith("READY "):
        _stop_fixture(proc, None)
        raise RuntimeError(f"fixture did not report READY: {line!r} {ready.get('error', '')}")
    return proc, json.loads(line[len("READY "):]), title


@pytest.fixture
def live():
    with _SERIAL:
        engine = Engine()
        proc: subprocess.Popen[str] | None = None
        hwnd: int | None = None
        try:
            proc, info, title = _launch_fixture(FIXTURE_TIMEOUT)
            hwnd = int(info["hwnd"])
            pid = int(info["pid"])
            controls = {name: int(handle) for name, handle in info["controls"].items()}
            dispatches: list[tuple[tuple, dict]] = []
            real_dispatch = engine.uia.dispatch

            def recording_dispatch(*args, **kwargs):
                dispatches.append((args, kwargs))
                return real_dispatch(*args, **kwargs)

            engine.uia.dispatch = recording_dispatch
            listed = engine.list_targets().payload
            rows = [row for row in listed["windows"] if row["pid"] == pid and row["title"] == title]
            assert len(rows) == 1, rows
            session = LiveSession(proc, hwnd, pid, title, controls, rows[0]["target"], engine, dispatches)
            yield session
        finally:
            try:
                engine.close()
            finally:
                if proc is not None:
                    _stop_fixture(proc, hwnd)


def _look(session: LiveSession, image: str = "never") -> dict:
    result = session.engine.look(session.token, image=image)
    assert result.payload["ok"] is True
    return result.payload


def _find_node(payload: dict, role: str, name: str) -> dict:
    matches = [node for node in payload["nodes"] if node["role"] == role and node["name"] == name]
    assert len(matches) == 1, [(node["role"], node["name"]) for node in payload["nodes"]]
    return matches[0]


def _view_from_meta(meta: dict) -> View:
    origin_x, origin_y, native_w, native_h = (int(value) for value in meta["source_px"])
    image_w, image_h = (int(value) for value in meta["image_size"])
    return View(
        id=str(meta["id"]),
        obs_id=str(meta["observation"]),
        origin_x=origin_x,
        origin_y=origin_y,
        native_w=native_w,
        native_h=native_h,
        image_w=image_w,
        image_h=image_h,
        label=str(meta["label"]),
    )


def _assert_png(result, size: list[int]) -> None:
    assert isinstance(result.image, bytes)
    assert result.mime == "image/png"
    assert result.image.startswith(PNG_MAGIC)
    with Image.open(io.BytesIO(result.image)) as image:
        assert image.format == "PNG"
        assert list(image.size) == size
        image.load()


def _zoom(live: LiveSession, base_meta: dict, center: tuple[int, int], *, width: int = 96, height: int = 64) -> tuple[dict, View]:
    base = _view_from_meta(base_meta)
    image_x, image_y = base.to_image(*center)
    left = min(max(0, image_x - width // 2), base.image_w - width)
    top = min(max(0, image_y - height // 2), base.image_h - height)
    result = live.engine.look(live.token, zoom={"view": base.id, "box": [left, top, width, height], "scale": 3})
    assert result.payload["ok"] is True
    view = _view_from_meta(result.payload["view"])
    _assert_png(result, result.payload["view"]["image_size"])
    return result.payload, view


def test_targets_and_look_expose_named_controls_without_password_value(live):
    listed = live.engine.list_targets().payload
    assert listed["ok"] is True
    rows = [row for row in listed["windows"] if row["pid"] == live.pid and row["title"] == live.title]
    assert len(rows) == 1
    assert rows[0]["target"] == live.token
    assert rows[0]["minimized"] is False

    observation = live.engine.look(live.token, image="never")
    payload = observation.payload
    assert payload["ok"] is True
    assert observation.image is None
    assert payload["coverage"] == {"complete": True, "unreadable": 0, "omitted": 0, "capture_error": None}

    edit = _find_node(payload, "Edit", "Name")
    save = _find_node(payload, "Button", "Save")
    checkbox = _find_node(payload, "CheckBox", "Enable feature")
    password = _find_node(payload, "Edit", "API key")
    assert edit.get("value") == "initial name"
    assert "set" in edit["actions"]
    assert "invoke" in save["actions"]
    assert "toggle" in checkbox["actions"]
    assert checkbox["states"] == ["unchecked"]

    assert password.get("password") is True
    assert "value" not in password
    assert "set" not in password["actions"]
    assert "fixture-secret-123" not in json.dumps(payload)


def test_set_derives_confirmation_and_identical_retry_is_already_without_dispatch(live):
    observation = _look(live)
    edit = _find_node(observation, "Edit", "Name")
    text = "Ada Lovelace live"
    claim = [{"value": {"ref": edit["ref"], "equals": text}}]

    result = live.engine.act(live.token, action="set", ref=edit["ref"], text=text)
    payload = result.payload
    assert payload["ok"] is True
    assert payload["verdict"] == "confirmed"
    assert payload["claim"] == claim
    assert payload["claim_met"] is True
    assert payload["via"] == "ValuePattern"
    assert payload["probes"] > 0
    changed = [entry for entry in payload["delta"]["changed"] if entry["ref"] == edit["ref"]]
    assert len(changed) == 1
    assert "value" in changed[0]["fields"]
    assert changed[0].get("value") == text
    assert payload["evidence"]["delta"] == payload["delta"]
    assert len(live.dispatches) == 1
    assert _control_text(live.controls["name_edit"]) == text

    sent_before = len(live.dispatches)
    again = live.engine.act(live.token, action="set", ref=edit["ref"], text=text).payload
    assert again["verdict"] == "already"
    assert again["via"] is None
    assert again["claim"] == claim
    assert again["claim_met"] is True
    assert again["probes"] == 0
    assert again["elapsed_ms"] == 0
    assert again["watch"]["strikes"] == 0
    assert "nothing was sent" in again["evidence"]["message"]
    assert len(live.dispatches) == sent_before
    assert _control_text(live.controls["name_edit"]) == text

    fresh = _look(live)
    assert _find_node(fresh, "Edit", "Name").get("value") == text


def test_toggle_checkbox_then_invoke_save_changes_status(live):
    observation = _look(live)
    checkbox = _find_node(observation, "CheckBox", "Enable feature")
    toggle_claim = [{"checked": {"ref": checkbox["ref"], "equals": True}}]
    sent_before = len(live.dispatches)
    toggled = live.engine.act(live.token, action="press", ref=checkbox["ref"]).payload
    assert toggled["ok"] is True
    assert toggled["verdict"] == "confirmed"
    assert toggled["via"] == "TogglePattern"
    assert toggled["claim"] == toggle_claim
    assert toggled["claim_met"] is True
    assert toggled["probes"] > 0
    assert len(live.dispatches) == sent_before + 1
    assert int(_user32.SendMessageW(live.controls["enable_check"], _BM_GETCHECK, 0, 0)) == 1

    fresh = _look(live)
    checkbox_now = _find_node(fresh, "CheckBox", "Enable feature")
    assert "checked" in checkbox_now["states"]
    assert checkbox_now["ref"] == checkbox["ref"]
    save = _find_node(fresh, "Button", "Save")
    sent_before = len(live.dispatches)
    saved = live.engine.act(live.token, action="press", ref=save["ref"]).payload
    assert saved["ok"] is True
    assert saved["verdict"] == "changed"
    assert saved["via"] == "InvokePattern"
    assert saved["claim_met"] is None
    assert saved["probes"] > 0
    assert saved["delta"]
    assert saved["evidence"]["delta"] == saved["delta"]
    assert len(live.dispatches) == sent_before + 1
    assert _control_text(live.controls["status_label"]) == "Saved"

    fresh = _look(live)
    assert _find_node(fresh, "Text", "Saved")["name"] == "Saved"
    assert _find_node(fresh, "CheckBox", "Enable feature")["states"] == ["checked"]


def test_inert_press_blocks_after_two_unchanged_strikes_with_fresh_evidence(live):
    observation = _look(live)
    noop = _find_node(observation, "Button", "Do nothing")
    initial_status = _control_text(live.controls["status_label"])
    initial_name = _control_text(live.controls["name_edit"])
    assert initial_status == "Ready"
    attempts: list[dict] = []
    sent_before = len(live.dispatches)

    while True:
        attempt = live.engine.act(live.token, action="press", ref=noop["ref"]).payload
        attempts.append(attempt)
        assert attempt["ok"] is True
        assert attempt["via"] == "InvokePattern"
        assert len(live.dispatches) == sent_before + len(attempts)
        assert _control_text(live.controls["status_label"]) == initial_status
        assert _control_text(live.controls["name_edit"]) == initial_name
        if sum(1 for item in attempts[-2:] if item["verdict"] == "unchanged") == 2:
            break
        assert len(attempts) < 4, [(item["verdict"], item["watch"]) for item in attempts]

    assert attempts[0]["verdict"] in {"changed", "unchanged"}
    assert [item["verdict"] for item in attempts[-2:]] == ["unchanged", "unchanged"]
    assert attempts[-2]["watch"]["strikes"] == 1
    assert attempts[-1]["watch"]["strikes"] == 2
    assert attempts[-1]["watch"]["blocked"] is True
    sent_before = len(live.dispatches)

    with pytest.raises(HarnessError) as raised:
        live.engine.act(live.token, action="press", ref=noop["ref"])
    error = raised.value
    assert error.code == "LOOP_BLOCKED"
    assert error.fresh is not None
    assert error.fresh["ok"] is True
    assert error.fresh["target"] == live.token
    assert error.fresh["snapshot"] != attempts[-1]["snapshot"]
    assert _find_node(error.fresh, "Button", "Do nothing")["ref"] == noop["ref"]
    assert len(live.dispatches) == sent_before
    assert _control_text(live.controls["status_label"]) == initial_status
    assert _control_text(live.controls["name_edit"]) == initial_name
    fresh = _look(live)
    assert _find_node(fresh, "Text", "Ready")["name"] == "Ready"


def test_explicit_appears_claim_confirms_delayed_save_within_default_timeout(live):
    observation = _look(live)
    button = _find_node(observation, "Button", "Delayed save")
    expect = {"appears": {"role": "Text", "name": "Saved after delay"}}
    result = live.engine.act(live.token, action="press", ref=button["ref"], expect=expect)
    payload = result.payload
    assert payload["ok"] is True
    assert payload["verdict"] == "confirmed"
    assert payload["via"] == "InvokePattern"
    assert payload["claim"] == [expect]
    assert payload["claim_met"] is True
    assert payload["probes"] > 0
    assert 0 <= payload["elapsed_ms"] < 1600
    assert _control_text(live.controls["status_label"]) == "Saved after delay"
    fresh = _look(live)
    assert _find_node(fresh, "Text", "Saved after delay")["role"] == "Text"


def test_image_look_and_zoom_return_png_and_round_trip_mapping(live):
    observation = live.engine.look(live.token, image="always")
    payload = observation.payload
    assert payload["ok"] is True
    assert payload["image"]["mime"] == "image/png"
    base_meta = payload["image"]["view"]
    assert base_meta["label"] == "window"
    assert base_meta == payload["views"][0]
    _assert_png(observation, base_meta["image_size"])
    base = _view_from_meta(base_meta)
    assert base_meta["source_px"] == payload["bounds"]
    assert base.native_w == base.image_w and base.native_h == base.image_h
    assert base.to_screen(0, 0) == (base.origin_x, base.origin_y)
    assert base.to_screen(base.image_w - 1, base.image_h - 1) == (
        base.origin_x + base.native_w - 1,
        base.origin_y + base.native_h - 1,
    )
    with pytest.raises(ValueError):
        base.to_screen(base.image_w, 0)

    center = _control_center(live, "save_button")
    image_point = base.to_image(*center)
    assert image_point is not None
    assert base.to_screen(*image_point) == center
    zoom_payload, zoom = _zoom(live, base_meta, center)
    assert zoom_payload["snapshot"] == payload["snapshot"]
    assert zoom_payload["scale"] == 3
    assert zoom_payload["view"]["label"] == "zoom"
    assert zoom_payload["view"]["observation"] == payload["snapshot"]
    assert zoom_payload["view"]["image_size"] == [96 * 3, 64 * 3]
    assert str(zoom.origin_x) in zoom_payload["mapping"]
    assert str(zoom.origin_y) in zoom_payload["mapping"]
    assert "floor(image_x / 3)" in zoom_payload["mapping"]
    assert "floor(image_y / 3)" in zoom_payload["mapping"]
    assert zoom_payload["agent_input_coords"].startswith("Use act click with at={view,x,y}")
    zoom_point = zoom.to_image(*center)
    assert zoom_point is not None
    assert zoom.to_screen(*zoom_point) == center


def test_mapped_click_needs_foreground_then_pointer_click_saves(live):
    center = _control_center(live, "save_button")
    observation = live.engine.look(live.token, image="always")
    assert observation.payload["foreground"] is False
    zoom_payload, zoom = _zoom(live, observation.payload["image"]["view"], center)
    image_point = zoom.to_image(*center)
    assert image_point is not None
    assert zoom.to_screen(*image_point) == center

    sent_before = len(live.dispatches)
    with pytest.raises(HarnessError) as raised:
        live.engine.act(
            live.token,
            action="click",
            at={"view": zoom_payload["view"]["id"], "x": image_point[0], "y": image_point[1]},
        )
    error = raised.value
    assert error.code == "NEEDS_FOREGROUND"
    assert error.fresh is not None and error.fresh["nodes"]
    assert len(live.dispatches) == sent_before
    assert _control_text(live.controls["status_label"]) == "Ready"

    observation = live.engine.look(live.token, image="always")
    assert observation.payload["foreground"] is False
    zoom_payload, zoom = _zoom(live, observation.payload["image"]["view"], center)
    image_point = zoom.to_image(*center)
    assert image_point is not None
    assert zoom.to_screen(*image_point) == center
    result = live.engine.act(
        live.token,
        action="click",
        at={"view": zoom_payload["view"]["id"], "x": image_point[0], "y": image_point[1]},
        foreground=True,
    )
    payload = result.payload
    assert payload["ok"] is True
    assert payload["via"] == "pointer"
    assert payload["verdict"] == "changed"
    assert payload["claim_met"] is None
    assert payload["probes"] > 0
    assert len(live.dispatches) == sent_before
    assert _control_text(live.controls["status_label"]) == "Saved"
    fresh = _look(live)
    assert _find_node(fresh, "Text", "Saved")["name"] == "Saved"


def test_malformed_expect_and_unknown_refs_are_errors_without_dispatch(live):
    observation = _look(live)
    save = _find_node(observation, "Button", "Save")
    sent_before = len(live.dispatches)

    with pytest.raises((ValueError, HarnessError)) as malformed:
        live.engine.act(
            live.token,
            action="press",
            ref=save["ref"],
            expect={"value": {"ref": save["ref"], "equals": 123}},
        )
    assert "expect[0]" in str(malformed.value)
    assert len(live.dispatches) == sent_before
    assert _control_text(live.controls["status_label"]) == "Ready"
    recovered = _look(live)
    assert _find_node(recovered, "Text", "Ready")["role"] == "Text"

    with pytest.raises(HarnessError) as missing_ref:
        live.engine.act(
            live.token,
            action="press",
            ref=save["ref"],
            expect={"value": {"ref": "e999999", "equals": "Saved"}},
        )
    assert missing_ref.value.code == "BAD_ARGS"
    assert len(live.dispatches) == sent_before
    assert _control_text(live.controls["status_label"]) == "Ready"
    recovered = _look(live)
    assert _find_node(recovered, "Button", "Save")["ref"] == save["ref"]

    with pytest.raises(HarnessError) as unknown_ref:
        live.engine.act(live.token, action="press", ref="e999999")
    assert unknown_ref.value.code == "REF_STALE"
    assert unknown_ref.value.fresh is not None and unknown_ref.value.fresh["nodes"]
    assert len(live.dispatches) == sent_before
    assert _control_text(live.controls["status_label"]) == "Ready"
    recovered = _look(live)
    assert _find_node(recovered, "Button", "Save")["role"] == "Button"


def test_malformed_expect_is_actionable_bad_args(live):
    observation = _look(live)
    save = _find_node(observation, "Button", "Save")
    sent_before = len(live.dispatches)
    with pytest.raises(HarnessError) as raised:
        live.engine.act(live.token, action="press", ref=save["ref"], expect={"bogus": True})
    assert raised.value.code == "BAD_ARGS"
    assert len(live.dispatches) == sent_before
