"""Live Engine coverage for pixels-only Tk canvas controls."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bettercomputeruse.domain import View
from bettercomputeruse.engine import Engine

pytestmark = pytest.mark.live

PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
FIXTURE = ROOT / "tests" / "fixtures" / "tk_canvas.py"
READY_TIMEOUT = 5.0
FIXTURE_TIMEOUT = 12.0
INITIAL_STATE = {"status": "READY", "advance_counter": 0, "noop_hidden_counter": 0}
FINAL_STATE = {"status": "DONE 1", "advance_counter": 1, "noop_hidden_counter": 0}
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
ADVANCE_FILL = (34, 197, 94)
_SERIAL = threading.Lock()


def _stop_fixture(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.poll() is None:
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
                except OSError:
                    pass


def _launch_fixture(title: str, state_path: Path) -> tuple[subprocess.Popen[str], dict]:
    proc = subprocess.Popen(
        [
            str(PYTHON),
            "-u",
            str(FIXTURE),
            "--timeout",
            str(FIXTURE_TIMEOUT),
            "--title",
            title,
            "--state-file",
            str(state_path),
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    ready: dict[str, str] = {}

    def read_ready() -> None:
        try:
            ready["line"] = proc.stdout.readline() if proc.stdout is not None else ""
        except Exception as exc:
            ready["error"] = repr(exc)

    reader = threading.Thread(target=read_ready, daemon=True)
    reader.start()
    reader.join(READY_TIMEOUT)
    line = ready.get("line", "")
    if reader.is_alive() or ready.get("error") or not line.startswith("READY "):
        _stop_fixture(proc)
        raise AssertionError(f"fixture did not report READY: {line!r} {ready.get('error', '')}")
    try:
        info = json.loads(line.removeprefix("READY "))
    except json.JSONDecodeError:
        _stop_fixture(proc)
        raise
    return proc, info


def _read_state(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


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


def _decode_png(result) -> Image.Image:
    assert isinstance(result.image, bytes)
    assert result.mime == "image/png"
    assert result.image.startswith(PNG_MAGIC)
    image = Image.open(io.BytesIO(result.image))
    try:
        assert image.format == "PNG"
        image.load()
        return image.copy()
    finally:
        image.close()


def test_tk_canvas_auto_image_maps_hotspot_and_click_advances(tmp_path):
    with _SERIAL:
        assert PYTHON.is_file(), f"missing project interpreter: {PYTHON}"
        state_path = (tmp_path / "state.json").resolve()
        title = f"BCU Engine Tk Canvas {os.getpid()} {time.monotonic_ns()}"
        proc, ready = _launch_fixture(title, state_path)
        engine: Engine | None = None
        try:
            assert ready["pid"] != os.getpid()
            assert ready["title"] == title
            assert ready["semantic_uia_app_controls"] is False
            assert _read_state(state_path) == INITIAL_STATE
            engine = Engine()

            listed = engine.list_targets().payload
            assert listed["ok"] is True
            rows = [
                row
                for row in listed["windows"]
                if row["pid"] == ready["pid"] and row["title"] == title
            ]
            assert len(rows) == 1, rows
            token = rows[0]["target"]

            observation = engine.look(token, image="auto")
            payload = observation.payload
            assert payload["ok"] is True
            assert payload["target"] == token
            assert payload["title"] == title
            assert payload["coverage"] == {
                "complete": True,
                "unreadable": 0,
                "omitted": 0,
                "capture_error": None,
            }
            assert sum(len(node["actions"]) for node in payload["nodes"]) <= 3
            assert not any(node["name"] == "Advance" for node in payload["nodes"])
            assert payload["image"]["mime"] == "image/png"
            meta = payload["image"]["view"]
            assert meta["label"] == "window"
            assert meta in payload["views"]
            assert meta["source_px"] == payload["bounds"]
            assert meta["image_size"] == ready["client_size"]

            image = _decode_png(observation)
            assert list(image.size) == meta["image_size"]
            view = _view_from_meta(meta)
            advance_center = ready["hotspot_centers"]["advance"]
            advance_image = view.to_image(*advance_center)
            assert advance_image is not None
            assert view.to_screen(*advance_image) == tuple(advance_center)
            assert image.getpixel((advance_image[0], advance_image[1] - 30)) == ADVANCE_FILL
            with pytest.raises(ValueError):
                view.to_screen(view.image_w, 0)

            clicked = engine.act(
                token,
                action="click",
                at={"view": view.id, "x": advance_image[0], "y": advance_image[1]},
                foreground=True,
                wait_ms=4000,
            ).payload
            assert clicked["ok"] is True
            assert clicked["target"] == token
            assert clicked["action"] == "click"
            assert clicked["via"] == "pointer"
            assert clicked["verdict"] == "changed"
            assert clicked["claim_met"] is None
            assert clicked["probes"] > 0
            assert clicked["evidence"]["pixel"]["changed_pixels"] >= 64
            assert _read_state(state_path) == FINAL_STATE

            fresh = engine.look(token, image="auto")
            fresh_payload = fresh.payload
            assert fresh_payload["ok"] is True
            assert fresh_payload["foreground"] is True
            fresh_meta = fresh_payload["image"]["view"]
            assert fresh_meta["id"] != meta["id"]
            fresh_image = _decode_png(fresh)
            assert list(fresh_image.size) == fresh_meta["image_size"]
            assert fresh.image != observation.image
            assert _read_state(state_path) == FINAL_STATE
        finally:
            try:
                if engine is not None:
                    engine.close()
            finally:
                _stop_fixture(proc)
