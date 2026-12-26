"""Automated live MCP parity, feature, and red-team test suite for Blood vs Python.

Runs both the Blood MCP server (`blood/bcu.exe`) and the Python MCP server
(`.venv\\Scripts\\python.exe -m bettercomputeruse.server`) side-by-side over
official stdio MCP (`mcp.client.stdio` + `ClientSession`) against real Windows
fixture windows (`tests/fixtures/win32_window.py` and
`tests/fixtures/tk_canvas.py`), recording exact pass/fail/mistake counts.

Usage:
    .venv\\Scripts\\python.exe tools\\test_blood_mcp_parity.py ^
        --blood blood\\bcu.exe --out artifacts\\parity_report.json
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import io
import json
import os
import platform
import queue
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
LEGACY_PY_ROOT = ROOT / "legacy" / "python"
WIN32_FIXTURE = LEGACY_PY_ROOT / "tests" / "fixtures" / "win32_window.py"
TK_FIXTURE = LEGACY_PY_ROOT / "tests" / "fixtures" / "tk_canvas.py"
DEFAULT_BLOOD = ROOT / "bcu.exe"
DEFAULT_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"

EXPECTED_SERVER_NAME = "bettercomputeruse"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PASSWORD_SECRET = "fixture-secret-123"
MASK_RGB = (72, 72, 72)

# Win32 constants
_WM_CLOSE = 0x0010
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_WM_COMMAND = 0x0111
_BM_GETCHECK = 0x00F0
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_STILL_ACTIVE = 259
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ctypes Win32 declarations (explicit 64-bit-safe signatures)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL
_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.IsWindow.restype = wintypes.BOOL
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL
_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL
_user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
_user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = ctypes.c_void_p
_user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
_user32.SetClipboardData.restype = ctypes.c_void_p

_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_kernel32.GetExitCodeProcess.restype = wintypes.BOOL
_kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel32.TerminateProcess.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = ctypes.c_void_p
_kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
_kernel32.GlobalFree.restype = ctypes.c_void_p
_kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
_kernel32.GlobalUnlock.restype = wintypes.BOOL
_kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
_kernel32.GlobalSize.restype = ctypes.c_size_t


def _enable_dpi_awareness() -> None:
    try:
        _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        _user32.SetProcessDPIAware()
    except Exception:
        pass


# ---------- Direct Win32 ground-truth helpers ----------


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        _kernel32.CloseHandle(handle)


def terminate_pid(pid: int) -> None:
    if pid <= 0:
        return
    handle = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, int(pid))
    if not handle:
        return
    try:
        _kernel32.TerminateProcess(handle, 1)
    finally:
        _kernel32.CloseHandle(handle)


def win32_is_window(hwnd: int) -> bool:
    return bool(hwnd and _user32.IsWindow(int(hwnd)))


def win32_is_foreground(hwnd: int) -> bool:
    return bool(hwnd and int(_user32.GetForegroundWindow() or 0) == int(hwnd))


def win32_window_rect(hwnd: int) -> list[int]:
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
        raise OSError(ctypes.get_last_error(), f"GetWindowRect failed for hwnd={hwnd}")
    return [rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top]


def win32_control_text(hwnd: int) -> str:
    """Cross-process live control text via WM_GETTEXTLENGTH + WM_GETTEXT."""
    length = int(_user32.SendMessageW(int(hwnd), _WM_GETTEXTLENGTH, 0, 0))
    cap = max(length + 2, 256)
    buf = ctypes.create_unicode_buffer(cap)
    copied = int(_user32.SendMessageW(int(hwnd), _WM_GETTEXT, cap, ctypes.addressof(buf)))
    if copied <= 0:
        return ""
    return buf.value[:copied]


def win32_checkbox_checked(hwnd: int) -> bool:
    return int(_user32.SendMessageW(int(hwnd), _BM_GETCHECK, 0, 0)) == 1


def win32_trigger_fixture_button(window_hwnd: int, control_id: int) -> None:
    """Send BN_CLICKED directly to the win32_window.py WndProc without MCP involvement."""
    _user32.SendMessageW(int(window_hwnd), _WM_COMMAND, int(control_id) & 0xFFFF, 0)


def _open_clipboard_retry(attempts: int = 8) -> bool:
    for _ in range(attempts):
        if _user32.OpenClipboard(None):
            return True
        time.sleep(0.015)
    return False


def win32_clipboard_snapshot() -> tuple[bool, str | None]:
    """Return (has_unicode_text, text_or_none) from the OS clipboard."""
    if not _open_clipboard_retry():
        return False, None
    try:
        if not _user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return False, None
        handle = _user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return False, None
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return False, None
        try:
            text = ctypes.wstring_at(ptr)
            return True, text
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        _user32.CloseClipboard()


def win32_clipboard_restore(had_text: bool, text: str | None) -> None:
    """Restore saved clipboard text (or clear if originally empty)."""
    if not _open_clipboard_retry():
        return
    try:
        _user32.EmptyClipboard()
        if had_text and text is not None:
            encoded = (text + "\0").encode("utf-16-le")
            hmem = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
            if not hmem:
                return
            ptr = _kernel32.GlobalLock(hmem)
            if not ptr:
                _kernel32.GlobalFree(hmem)
                return
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                _kernel32.GlobalUnlock(hmem)
            if not _user32.SetClipboardData(_CF_UNICODETEXT, hmem):
                _kernel32.GlobalFree(hmem)
    finally:
        _user32.CloseClipboard()


# ---------- Job-Object-bound fixture lifecycle (zero orphan windows) ----------


class JobBoundFixture:
    """Owns one spawned fixture window bound to a KILL_ON_JOB_CLOSE Job Object."""

    def __init__(
        self,
        script_path: Path,
        python_exe: str,
        timeout_s: float,
        title: str,
        extra_args: Sequence[str] = (),
    ) -> None:
        self.script_path = script_path
        self.python_exe = python_exe
        self.timeout_s = timeout_s
        self.title = title
        self.extra_args = tuple(extra_args)
        self.proc: subprocess.Popen[str] | None = None
        self.info: dict[str, Any] = {}
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._job: Any = None
        self.job_attached = False
        self.job_note = ""

    @property
    def hwnd(self) -> int:
        return int(self.info["hwnd"])

    @property
    def pid(self) -> int:
        return int(self.info["pid"])

    @property
    def controls(self) -> dict[str, int]:
        raw = self.info.get("controls") or {}
        return {str(k): int(v) for k, v in raw.items()}

    def _attach_job(self) -> None:
        try:
            import win32job

            job = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
            win32job.AssignProcessToJobObject(job, self.proc._handle)  # type: ignore[union-attr]
            self._job = job
            self.job_attached = True
        except Exception as exc:
            self._job = None
            self.job_attached = False
            self.job_note = f"{type(exc).__name__}: {exc}"

    def _pump(self, stream: Any) -> None:
        try:
            for line in stream:
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def _stderr_tail(self, limit: int = 1200) -> str:
        if self.proc is None or self.proc.stderr is None:
            return ""
        if self.proc.poll() is None:
            return "(running)"
        try:
            return self.proc.stderr.read()[-limit:]
        except Exception:
            return ""

    def start(self, ready_timeout_s: float = 20.0) -> dict[str, Any]:
        if not self.script_path.is_file():
            raise RuntimeError(f"Fixture script missing: {self.script_path}")
        cmd = [
            self.python_exe,
            "-u",
            str(self.script_path),
            "--timeout",
            str(self.timeout_s),
            "--title",
            self.title,
            *self.extra_args,
        ]
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        )
        self._attach_job()
        threading.Thread(target=self._pump, args=(self.proc.stdout,), daemon=True).start()
        deadline = time.monotonic() + ready_timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.stop()
                raise RuntimeError(f"Fixture {self.script_path.name} did not print READY within {ready_timeout_s}s")
            try:
                line = self._lines.get(timeout=min(0.2, remaining))
            except queue.Empty:
                code = self.proc.poll()
                if code is not None:
                    err = self._stderr_tail()
                    self.stop()
                    raise RuntimeError(f"Fixture exited before READY (exit {code}): {err}")
                continue
            if line is None:
                err = self._stderr_tail()
                self.stop()
                raise RuntimeError(f"Fixture closed stdout before READY (exit {self.proc.poll()}): {err}")
            if line.startswith("READY "):
                self.info = json.loads(line[len("READY "):])
                return self.info

    def stop(self) -> dict[str, Any]:
        report: dict[str, Any] = {
            "fixture": self.script_path.name,
            "title": self.title,
            "pid": self.proc.pid if self.proc is not None else None,
            "job_object_attached": self.job_attached,
            "cleanup": "not_started",
        }
        hwnd = int(self.info["hwnd"]) if "hwnd" in self.info else 0
        if hwnd and win32_is_window(hwnd):
            try:
                _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self.proc is not None:
            if self.proc.poll() is None:
                try:
                    self.proc.wait(timeout=1.2)
                    report["cleanup"] = "WM_CLOSE"
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=2.0)
                        report["cleanup"] = "terminate"
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=3.0)
                        report["cleanup"] = "kill"
            else:
                report["cleanup"] = "already_exited"
            report["exit_code"] = self.proc.returncode
            report["alive_after_stop"] = self.proc.poll() is None
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if self._job is not None:
            try:
                import win32api

                win32api.CloseHandle(self._job)
                report["job_closed"] = True
            except Exception as exc:
                report["job_closed"] = False
                report["job_close_error"] = f"{type(exc).__name__}: {exc}"
            self._job = None
        payload_pid = self.info.get("pid")
        if payload_pid:
            owner_pid = int(payload_pid)
            report["window_owner_pid"] = owner_pid
            deadline = time.monotonic() + 2.5
            while pid_alive(owner_pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            report["window_owner_alive_after_stop"] = pid_alive(owner_pid)
        return report


# ---------- MCP response parsing & result types ----------


@dataclass
class ParsedToolResponse:
    tool: str
    is_error: bool
    raw_text: str
    payload: dict[str, Any] | None
    payload_bytes: int
    image_bytes: bytes | None
    image_mime: str | None
    elapsed_ms: float
    json_error: str | None = None

    @property
    def error_code(self) -> str | None:
        if not isinstance(self.payload, dict):
            return None
        err = self.payload.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            return str(code) if isinstance(code, str) else None
        return None

    @property
    def error_message(self) -> str | None:
        if not isinstance(self.payload, dict):
            return None
        err = self.payload.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            return str(msg) if isinstance(msg, str) else None
        return None

    @property
    def fresh(self) -> dict[str, Any] | None:
        if not isinstance(self.payload, dict):
            return None
        val = self.payload.get("fresh")
        return val if isinstance(val, dict) else None


@dataclass
class TestCaseResult:
    id: str
    suite: str  # "shared_parity" | "blood_exclusive"
    backend: str  # "blood" | "python"
    status: str  # "PASS" | "FAIL" | "ERROR" | "SKIP"
    passed: bool
    mistakes: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    metrics: dict[str, Any] = field(default_factory=dict)
    detail: str = ""


class CheckContext:
    """Collects exact mistake records inside one test case."""

    def __init__(self) -> None:
        self.mistakes: list[str] = []
        self.metrics: dict[str, Any] = {}
        self.notes: list[str] = []

    def check(self, condition: bool, message: str) -> bool:
        if not condition:
            self.mistakes.append(message)
        return condition

    def fail(self, message: str) -> None:
        self.mistakes.append(message)


async def call_tool_parsed(
    session: ClientSession,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout_s: float = 25.0,
) -> ParsedToolResponse:
    t0 = time.perf_counter()
    async with asyncio.timeout(timeout_s):
        result = await session.call_tool(name, arguments=arguments or {})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    text_parts: list[str] = []
    image_bytes: bytes | None = None
    image_mime: str | None = None
    for block in list(result.content or []):
        kind = getattr(block, "type", None)
        if kind == "text":
            txt = getattr(block, "text", "")
            if isinstance(txt, str):
                text_parts.append(txt)
        elif kind == "image":
            b64 = getattr(block, "data", None)
            mime = getattr(block, "mime_type", None) or getattr(block, "mimeType", None)
            if isinstance(b64, str) and image_bytes is None:
                image_bytes = base64.b64decode(b64)
                image_mime = str(mime) if mime is not None else None

    raw_text = "\n".join(text_parts)
    payload: dict[str, Any] | None = None
    json_error: str | None = None
    if raw_text.strip():
        candidate = raw_text.strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                payload = parsed
            else:
                json_error = f"Expected JSON object, got {type(parsed).__name__}"
        except json.JSONDecodeError as exc:
            # Python MCP SDK prefixes ToolError messages with "Error executing tool <name>: {...}"
            brace_idx = candidate.find("{")
            if bool(result.is_error) and brace_idx > 0 and candidate.startswith("Error executing tool "):
                try:
                    parsed = json.loads(candidate[brace_idx:])
                    if isinstance(parsed, dict):
                        payload = parsed
                    else:
                        json_error = f"Expected JSON object after SDK prefix, got {type(parsed).__name__}"
                except json.JSONDecodeError as inner_exc:
                    json_error = f"Invalid JSON payload: {inner_exc}"
            else:
                json_error = f"Invalid JSON payload: {exc}"
    else:
        json_error = "Empty text response from tool"

    return ParsedToolResponse(
        tool=name,
        is_error=bool(result.is_error),
        raw_text=raw_text,
        payload=payload,
        payload_bytes=len(raw_text.encode("utf-8")),
        image_bytes=image_bytes,
        image_mime=image_mime,
        elapsed_ms=round(elapsed_ms, 2),
        json_error=json_error,
    )


def decode_png(raw: bytes | None) -> tuple[Image.Image | None, str | None]:
    if raw is None:
        return None, "No image bytes returned"
    if not raw.startswith(PNG_MAGIC):
        return None, f"Invalid PNG magic header: {raw[:8]!r}"
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format != "PNG":
                return None, f"Expected PNG format, got {img.format!r}"
            img.load()
            return img.convert("RGB").copy(), None
    except Exception as exc:
        return None, f"PNG decode failed: {type(exc).__name__}: {exc}"


def find_node(nodes: list[dict[str, Any]], role: str, name: str) -> dict[str, Any] | None:
    role_cf = role.casefold()
    matches = [
        n for n in nodes
        if isinstance(n, dict)
        and str(n.get("role", "")).casefold() == role_cf
        and str(n.get("name", "")) == name
    ]
    return matches[0] if len(matches) == 1 else None


def find_nodes_by_name(nodes: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [n for n in nodes if isinstance(n, dict) and str(n.get("name", "")) == name]


def view_to_image(view_meta: dict[str, Any], screen_x: int, screen_y: int) -> tuple[int, int] | None:
    ox, oy, nw, nh = (int(v) for v in view_meta["source_px"])
    iw, ih = (int(v) for v in view_meta["image_size"])
    dx = screen_x - ox
    dy = screen_y - oy
    if not (0 <= dx < nw and 0 <= dy < nh) or nw <= 0 or nh <= 0:
        return None
    ix = ((dx * 2 + 1) * iw) // (2 * nw)
    iy = ((dy * 2 + 1) * ih) // (2 * nh)
    return ix, iy


# ---------- Backend session runner ----------


@dataclass
class RunState:
    backend: str
    run_id: str
    python_exe: str
    timeout_s: float
    fixture_timeout_s: float
    win_fixture: JobBoundFixture
    target_token: str | None = None
    refs: dict[str, str] = field(default_factory=dict)
    tools_listed: list[str] = field(default_factory=list)
    cleanup_reports: list[dict[str, Any]] = field(default_factory=list)


async def _run_case(
    test_id: str,
    suite: str,
    backend: str,
    fn: Callable[[CheckContext], Awaitable[None]],
) -> TestCaseResult:
    ctx = CheckContext()
    t0 = time.perf_counter()
    status = "PASS"
    try:
        await fn(ctx)
        if ctx.mistakes:
            status = "FAIL"
    except Exception as exc:
        status = "ERROR"
        ctx.mistakes.append(f"Unhandled {type(exc).__name__}: {exc}")
        ctx.notes.append(traceback.format_exc(limit=4).strip())
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    passed = status == "PASS" and not ctx.mistakes
    detail = "; ".join(ctx.notes) if ctx.notes else ("ok" if passed else "; ".join(ctx.mistakes[:3]))
    return TestCaseResult(
        id=test_id,
        suite=suite,
        backend=backend,
        status=status,
        passed=passed,
        mistakes=ctx.mistakes,
        elapsed_ms=elapsed_ms,
        metrics=ctx.metrics,
        detail=detail[:400],
    )


def _server_env_clean(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("BCU_ALLOW_PROCESSES", None)
    if extra:
        env.update(extra)
    return env


def _server_params(backend: str, blood_exe: Path, python_exe: str) -> StdioServerParameters:
    if backend == "blood":
        return StdioServerParameters(
            command=str(blood_exe),
            args=[],
            env=_server_env_clean(),
        )
    if backend == "python":
        existing_pp = os.environ.get("PYTHONPATH", "")
        src_str = str(LEGACY_PY_ROOT / "src")
        pp = f"{src_str}{os.pathsep}{existing_pp}" if existing_pp else src_str
        return StdioServerParameters(
            command=python_exe,
            args=["-m", "bettercomputeruse.server"],
            env=_server_env_clean({"PYTHONPATH": pp}),
        )
    raise ValueError(f"Unknown backend: {backend}")


async def _refresh_win32_refs(session: ClientSession, state: RunState) -> dict[str, Any] | None:
    if not state.target_token:
        return None
    resp = await call_tool_parsed(
        session,
        "look",
        {"target": state.target_token, "image": "never"},
        timeout_s=state.timeout_s,
    )
    if resp.is_error or not resp.payload or not resp.payload.get("ok"):
        return None
    nodes = resp.payload.get("nodes") or []
    mapping = [
        ("save", "Button", "Save"),
        ("noop", "Button", "Do nothing"),
        ("delayed", "Button", "Delayed save"),
        ("reset", "Button", "Reset"),
        ("name_edit", "Edit", "Name"),
        ("checkbox", "CheckBox", "Enable feature"),
        ("password_edit", "Edit", "API key"),
    ]
    for key, role, name in mapping:
        node = find_node(nodes, role, name)
        if node and isinstance(node.get("ref"), str):
            state.refs[key] = node["ref"]
    return resp.payload


async def _ensure_status_ready(session: ClientSession, state: RunState) -> None:
    if win32_control_text(state.win_fixture.controls["status_label"]) == "Ready":
        return
    if "reset" not in state.refs:
        await _refresh_win32_refs(session, state)
    reset_ref = state.refs.get("reset")
    if reset_ref and state.target_token:
        await call_tool_parsed(
            session,
            "act",
            {
                "target": state.target_token,
                "action": "press",
                "ref": reset_ref,
                "expect": {"appears": {"role": "Text", "name": "Ready"}},
                "wait_ms": 1500,
            },
            timeout_s=state.timeout_s,
        )
    if win32_control_text(state.win_fixture.controls["status_label"]) != "Ready":
        win32_trigger_fixture_button(state.win_fixture.hwnd, 1006)
        time.sleep(0.05)


# ---------- Shared Parity & Red-Team Tests (1..14) ----------


async def run_shared_suite(
    session: ClientSession,
    state: RunState,
) -> list[TestCaseResult]:
    results: list[TestCaseResult] = []
    backend = state.backend
    suite = "shared_parity"

    # 1. mcp_initialize_and_list
    async def t01_init_list(ctx: CheckContext) -> None:
        async with asyncio.timeout(state.timeout_s):
            initialized = await session.initialize()
            listing = await session.list_tools()
        server_name = initialized.server_info.name
        ctx.metrics["server_name"] = server_name
        ctx.metrics["server_version"] = initialized.server_info.version
        ctx.metrics["protocol_version"] = initialized.protocol_version
        ctx.check(
            server_name == EXPECTED_SERVER_NAME,
            f"serverInfo.name={server_name!r}, expected {EXPECTED_SERVER_NAME!r}",
        )
        tools = list(listing.tools)
        names = [t.name for t in tools]
        state.tools_listed = names
        ctx.metrics["tools"] = names
        ctx.metrics["tool_count"] = len(names)
        for required in ("targets", "look", "act"):
            ctx.check(required in names, f"Missing required core tool {required!r} in tools/list")
        if backend == "blood":
            for extra in ("batch", "clipboard", "launch", "shell"):
                ctx.check(extra in names, f"Blood server missing expected tool {extra!r} in tools/list")
        for tool in tools:
            schema = tool.input_schema
            ctx.check(
                isinstance(schema, dict) and schema.get("type") == "object",
                f"Tool {tool.name!r} has invalid inputSchema type: {schema!r}",
            )
            props = schema.get("properties") if isinstance(schema, dict) else None
            ctx.check(
                isinstance(props, dict),
                f"Tool {tool.name!r} inputSchema missing 'properties' object",
            )
        ctx.notes.append(f"server={server_name} v={initialized.server_info.version} tools={len(names)}")

    results.append(await _run_case("mcp_initialize_and_list", suite, backend, t01_init_list))

    # 2. targets_finds_fixture
    async def t02_targets(ctx: CheckContext) -> None:
        resp = await call_tool_parsed(session, "targets", {}, timeout_s=state.timeout_s)
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.metrics["payload_bytes"] = resp.payload_bytes
        ctx.check(not resp.is_error, f"targets returned isError=True: {resp.raw_text[:200]}")
        ctx.check(resp.json_error is None, f"targets JSON error: {resp.json_error}")
        payload = resp.payload or {}
        ctx.check(payload.get("ok") is True, f"targets payload.ok != True: {payload.get('ok')!r}")
        windows = payload.get("windows")
        if not ctx.check(isinstance(windows, list), "targets payload.windows is not a list"):
            return
        matches = [
            row for row in windows
            if isinstance(row, dict)
            and row.get("pid") == state.win_fixture.pid
            and row.get("title") == state.win_fixture.title
        ]
        if not ctx.check(len(matches) == 1, f"Expected 1 target matching fixture pid={state.win_fixture.pid}, found {len(matches)}"):
            return
        row = matches[0]
        token = row.get("target")
        ctx.check(isinstance(token, str) and token.startswith("t"), f"Invalid target token: {token!r}")
        ctx.check(row.get("title") == state.win_fixture.title, f"Title mismatch: {row.get('title')!r}")
        proc_name = row.get("process")
        ctx.check(
            isinstance(proc_name, str) and proc_name.lower().endswith(".exe"),
            f"Unexpected process name: {proc_name!r}",
        )
        expected_bounds = win32_window_rect(state.win_fixture.hwnd)
        ctx.check(
            row.get("bounds") == expected_bounds,
            f"Bounds mismatch: got {row.get('bounds')!r}, Win32 GetWindowRect={expected_bounds!r}",
        )
        ctx.check(row.get("elevated") is False, f"Expected elevated=False, got {row.get('elevated')!r}")
        ctx.check(row.get("minimized") is False, f"Expected minimized=False, got {row.get('minimized')!r}")
        if isinstance(token, str):
            state.target_token = token
        ctx.notes.append(f"token={token} process={proc_name} bounds={row.get('bounds')}")

    results.append(await _run_case("targets_finds_fixture", suite, backend, t02_targets))

    # 3. look_nodes_and_password_omission
    async def t03_look_nodes(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Skipped: no target token from test 2"):
            return
        resp = await call_tool_parsed(
            session,
            "look",
            {"target": state.target_token, "image": "never"},
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.metrics["payload_bytes"] = resp.payload_bytes
        ctx.check(not resp.is_error, f"look(never) returned isError=True: {resp.raw_text[:200]}")
        ctx.check(resp.image_bytes is None, "look(image='never') unexpectedly attached an image")
        ctx.check(
            PASSWORD_SECRET not in resp.raw_text,
            "CRITICAL PRIVACY LEAK: password secret appeared in look(never) payload!",
        )
        payload = resp.payload or {}
        ctx.check(payload.get("ok") is True, f"look payload.ok != True: {payload.get('ok')!r}")
        cov = payload.get("coverage") or {}
        ctx.check(cov.get("complete") is True, f"coverage.complete != True: {cov!r}")
        ctx.check(cov.get("unreadable") == 0, f"coverage.unreadable != 0: {cov!r}")
        nodes = payload.get("nodes")
        if not ctx.check(isinstance(nodes, list), "look payload.nodes is not a list"):
            return
        ctx.metrics["node_count"] = len(nodes)

        required_specs = [
            ("save", "Button", "Save", "invoke"),
            ("noop", "Button", "Do nothing", "invoke"),
            ("delayed", "Button", "Delayed save", "invoke"),
            ("reset", "Button", "Reset", "invoke"),
            ("name_edit", "Edit", "Name", "set"),
            ("checkbox", "CheckBox", "Enable feature", "toggle"),
            ("password_edit", "Edit", "API key", None),
        ]
        for key, role, name, expected_action in required_specs:
            node = find_node(nodes, role, name)
            if ctx.check(node is not None, f"Missing expected control role={role!r} name={name!r}"):
                assert node is not None
                ref = node.get("ref")
                ctx.check(isinstance(ref, str) and ref.startswith("e"), f"Invalid ref for {name!r}: {ref!r}")
                if isinstance(ref, str):
                    state.refs[key] = ref
                actions = node.get("actions") or []
                if expected_action is not None:
                    ctx.check(
                        expected_action in actions,
                        f"Control {name!r} missing expected action {expected_action!r} (got {actions!r})",
                    )
                if key == "name_edit":
                    ctx.check(
                        node.get("value") == "initial name",
                        f"Name edit initial value mismatch: got {node.get('value')!r}",
                    )
                if key == "checkbox":
                    ctx.check(
                        "unchecked" in (node.get("states") or []),
                        f"Checkbox initial state missing 'unchecked': {node.get('states')!r}",
                    )
                if key == "password_edit":
                    ctx.check(node.get("password") is True, f"Password node missing password=True: {node!r}")
                    ctx.check("value" not in node, f"PRIVACY LEAK: password node included 'value' key: {node!r}")
                    ctx.check("set" not in actions, f"Password node must not expose 'set' action: {actions!r}")
        ctx.notes.append(f"nodes={len(nodes)} bytes={resp.payload_bytes} password_omitted=True")

    results.append(await _run_case("look_nodes_and_password_omission", suite, backend, t03_look_nodes))

    # 4. look_image_password_masking
    async def t04_look_image_mask(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Skipped: no target token"):
            return
        resp = await call_tool_parsed(
            session,
            "look",
            {"target": state.target_token, "image": "always"},
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.metrics["payload_bytes"] = resp.payload_bytes
        ctx.metrics["image_bytes"] = len(resp.image_bytes) if resp.image_bytes else 0
        ctx.check(not resp.is_error, f"look(always) returned isError=True: {resp.raw_text[:200]}")
        ctx.check(
            PASSWORD_SECRET not in resp.raw_text,
            "CRITICAL PRIVACY LEAK: password secret appeared in look(always) payload!",
        )
        payload = resp.payload or {}
        ctx.check(payload.get("ok") is True, "look(always) payload.ok != True")
        ctx.check(resp.image_mime == "image/png", f"Expected image/png MIME, got {resp.image_mime!r}")
        img, err = decode_png(resp.image_bytes)
        if not ctx.check(img is not None, f"PNG verification failed: {err}"):
            return
        assert img is not None
        img_meta = (payload.get("image") or {}) if isinstance(payload.get("image"), dict) else {}
        view_meta = img_meta.get("view")
        if not ctx.check(isinstance(view_meta, dict), f"Missing payload.image.view metadata: {img_meta!r}"):
            return
        expected_size = view_meta.get("image_size")
        ctx.check(
            list(img.size) == expected_size,
            f"Decoded PNG size {list(img.size)} != view.image_size {expected_size}",
        )
        ctx.metrics["image_size"] = list(img.size)

        # Verify interior pixels of the password_edit rectangle are opaque gray (72, 72, 72)
        pw_x, pw_y, pw_w, pw_h = win32_window_rect(state.win_fixture.controls["password_edit"])
        ox, oy, nw, nh = (int(v) for v in view_meta["source_px"])
        iw, ih = img.size
        px0 = max(0, ((pw_x - ox) * iw) // nw)
        py0 = max(0, ((pw_y - oy) * ih) // nh)
        px1 = min(iw, ((pw_x + pw_w - ox) * iw) // nw)
        py1 = min(ih, ((pw_y + pw_h - oy) * ih) // nh)
        inset_x0 = min(px1 - 1, px0 + 4)
        inset_x1 = max(inset_x0 + 1, px1 - 4)
        inset_y0 = min(py1 - 1, py0 + 4)
        inset_y1 = max(inset_y0 + 1, py1 - 4)
        ctx.check(
            inset_x1 > inset_x0 and inset_y1 > inset_y0,
            f"Password rect mapped to empty image area: [{px0},{py0},{px1},{py1}]",
        )
        sampled = 0
        mismatches: list[tuple[int, int, tuple[int, int, int]]] = []
        step_x = max(1, (inset_x1 - inset_x0) // 8)
        step_y = max(1, (inset_y1 - inset_y0) // 4)
        for sx in range(inset_x0, inset_x1, step_x):
            for sy in range(inset_y0, inset_y1, step_y):
                pixel = img.getpixel((sx, sy))
                sampled += 1
                if pixel != MASK_RGB:
                    mismatches.append((sx, sy, pixel))
        ctx.check(sampled >= 4, f"Too few interior password pixels sampled: {sampled}")
        ctx.check(
            len(mismatches) == 0,
            f"PASSWORD MASKING FAILED: {len(mismatches)}/{sampled} interior pixels != {MASK_RGB}; sample={mismatches[:3]}",
        )
        ctx.notes.append(f"png={img.size[0]}x{img.size[1]} ({len(resp.image_bytes or b'')}B) masked_px={sampled}/{sampled}")

    results.append(await _run_case("look_image_password_masking", suite, backend, t04_look_image_mask))

    # 5. act_set_and_readback_confirmed
    unique_name = f"parity-{backend}-{state.run_id}"

    async def t05_act_set_confirmed(ctx: CheckContext) -> None:
        name_ref = state.refs.get("name_edit")
        if not ctx.check(bool(state.target_token and name_ref), "Missing target token or name_edit ref"):
            return
        resp = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "set", "ref": name_ref, "text": unique_name},
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.metrics["payload_bytes"] = resp.payload_bytes
        ctx.check(not resp.is_error, f"act(set) returned isError=True: {resp.raw_text[:200]}")
        payload = resp.payload or {}
        ctx.check(payload.get("ok") is True, f"act(set) ok != True: {payload.get('ok')!r}")
        ctx.check(payload.get("verdict") == "confirmed", f"Expected verdict='confirmed', got {payload.get('verdict')!r}")
        ctx.check(payload.get("claim_met") is True, f"Expected claim_met=True, got {payload.get('claim_met')!r}")
        ctx.check(payload.get("via") == "ValuePattern", f"Expected via='ValuePattern', got {payload.get('via')!r}")
        actual = win32_control_text(state.win_fixture.controls["name_edit"])
        ctx.check(actual == unique_name, f"Win32 WM_GETTEXT mismatch: got {actual!r}, expected {unique_name!r}")
        ctx.metrics["verdict"] = payload.get("verdict")
        ctx.metrics["probes"] = payload.get("probes")
        ctx.notes.append(f"verdict={payload.get('verdict')} via={payload.get('via')} win32_match={actual == unique_name}")

    results.append(await _run_case("act_set_and_readback_confirmed", suite, backend, t05_act_set_confirmed))

    # 6. act_set_already_idempotent
    async def t06_act_set_already(ctx: CheckContext) -> None:
        name_ref = state.refs.get("name_edit")
        if not ctx.check(bool(state.target_token and name_ref), "Missing target token or name_edit ref"):
            return
        resp = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "set", "ref": name_ref, "text": unique_name},
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.check(not resp.is_error, f"act(set already) returned isError=True: {resp.raw_text[:200]}")
        payload = resp.payload or {}
        ctx.check(payload.get("ok") is True, "act(set already) ok != True")
        ctx.check(payload.get("verdict") == "already", f"Expected verdict='already', got {payload.get('verdict')!r}")
        ctx.check(payload.get("probes") == 0, f"Expected probes=0, got {payload.get('probes')!r}")
        ctx.check(payload.get("claim_met") is True, f"Expected claim_met=True, got {payload.get('claim_met')!r}")
        ctx.check(payload.get("via") is None, f"Expected via=None on already, got {payload.get('via')!r}")
        actual = win32_control_text(state.win_fixture.controls["name_edit"])
        ctx.check(actual == unique_name, f"Win32 edit text altered unexpectedly: {actual!r}")
        ctx.notes.append(f"verdict={payload.get('verdict')} probes={payload.get('probes')}")

    results.append(await _run_case("act_set_already_idempotent", suite, backend, t06_act_set_already))

    # 7. act_set_password_refused
    async def t07_act_set_password_refused(ctx: CheckContext) -> None:
        pw_ref = state.refs.get("password_edit")
        if not ctx.check(bool(state.target_token and pw_ref), "Missing target token or password_edit ref"):
            return
        resp = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "set", "ref": pw_ref, "text": "attempted-overwrite"},
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.check(resp.is_error is True, f"Expected isError=True on password set, got {resp.is_error!r}")
        ctx.check(
            resp.error_code == "PASSWORD_FIELD",
            f"Expected error.code='PASSWORD_FIELD', got {resp.error_code!r} (raw={resp.raw_text[:180]})",
        )
        ctx.check(
            PASSWORD_SECRET not in resp.raw_text,
            "CRITICAL PRIVACY LEAK: password secret leaked in PASSWORD_FIELD error/fresh payload!",
        )
        # Note: Windows blocks cross-process WM_GETTEXT on ES_PASSWORD edits (always returns empty),
        # so verify the fresh observation still marks the password field protected with no value.
        if isinstance(resp.fresh, dict) and isinstance(resp.fresh.get("nodes"), list):
            pw_fresh = find_node(resp.fresh["nodes"], "Edit", "API key")
            if pw_fresh is not None:
                ctx.check(pw_fresh.get("password") is True, f"Fresh password node lost password=True: {pw_fresh!r}")
                ctx.check("value" not in pw_fresh, f"PRIVACY LEAK: fresh password node exposed 'value': {pw_fresh!r}")
        ctx.notes.append(f"isError={resp.is_error} code={resp.error_code}")

    results.append(await _run_case("act_set_password_refused", suite, backend, t07_act_set_password_refused))

    # 8. act_press_invoke_confirmed
    async def t08_act_press_invoke(ctx: CheckContext) -> None:
        save_ref = state.refs.get("save")
        if not ctx.check(bool(state.target_token and save_ref), "Missing target token or save ref"):
            return
        await _ensure_status_ready(session, state)
        resp = await call_tool_parsed(
            session,
            "act",
            {
                "target": state.target_token,
                "action": "press",
                "ref": save_ref,
                "expect": {"appears": {"role": "Text", "name": "Saved"}},
            },
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.check(not resp.is_error, f"act(press Save) returned isError=True: {resp.raw_text[:200]}")
        payload = resp.payload or {}
        ctx.check(payload.get("ok") is True, "act(press Save) ok != True")
        ctx.check(payload.get("verdict") == "confirmed", f"Expected verdict='confirmed', got {payload.get('verdict')!r}")
        ctx.check(payload.get("claim_met") is True, f"Expected claim_met=True, got {payload.get('claim_met')!r}")
        ctx.check(payload.get("via") == "InvokePattern", f"Expected via='InvokePattern', got {payload.get('via')!r}")
        actual = win32_control_text(state.win_fixture.controls["status_label"])
        ctx.check(actual == "Saved", f"Win32 status_label mismatch: got {actual!r}, expected 'Saved'")
        ctx.notes.append(f"verdict={payload.get('verdict')} via={payload.get('via')} win32={actual!r}")

    results.append(await _run_case("act_press_invoke_confirmed", suite, backend, t08_act_press_invoke))

    # 9. act_press_toggle_checkbox
    async def t09_act_toggle_checkbox(ctx: CheckContext) -> None:
        cb_ref = state.refs.get("checkbox")
        if not ctx.check(bool(state.target_token and cb_ref), "Missing target token or checkbox ref"):
            return
        r1 = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "press", "ref": cb_ref},
            timeout_s=state.timeout_s,
        )
        ctx.check(not r1.is_error, f"1st toggle isError=True: {r1.raw_text[:180]}")
        p1 = r1.payload or {}
        ctx.check(p1.get("verdict") == "confirmed", f"1st toggle verdict={p1.get('verdict')!r}, expected 'confirmed'")
        ctx.check(p1.get("claim_met") is True, f"1st toggle claim_met={p1.get('claim_met')!r}")
        ctx.check(p1.get("via") == "TogglePattern", f"1st toggle via={p1.get('via')!r}, expected 'TogglePattern'")
        ctx.check(
            p1.get("claim") == [{"checked": {"ref": cb_ref, "equals": True}}],
            f"1st toggle derived claim mismatch: got {p1.get('claim')!r}",
        )
        ctx.check(
            win32_checkbox_checked(state.win_fixture.controls["enable_check"]) is True,
            "Win32 BM_GETCHECK after 1st toggle is not checked",
        )

        r2 = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "press", "ref": cb_ref},
            timeout_s=state.timeout_s,
        )
        ctx.check(not r2.is_error, f"2nd toggle isError=True: {r2.raw_text[:180]}")
        p2 = r2.payload or {}
        ctx.check(p2.get("verdict") == "confirmed", f"2nd toggle verdict={p2.get('verdict')!r}, expected 'confirmed'")
        ctx.check(p2.get("claim_met") is True, f"2nd toggle claim_met={p2.get('claim_met')!r}")
        ctx.check(p2.get("via") == "TogglePattern", f"2nd toggle via={p2.get('via')!r}, expected 'TogglePattern'")
        ctx.check(
            p2.get("claim") == [{"checked": {"ref": cb_ref, "equals": False}}],
            f"2nd toggle derived claim mismatch: got {p2.get('claim')!r}",
        )
        ctx.check(
            win32_checkbox_checked(state.win_fixture.controls["enable_check"]) is False,
            "Win32 BM_GETCHECK after 2nd toggle is not unchecked",
        )
        ctx.notes.append("toggled checked:true -> checked:false confirmed")

    results.append(await _run_case("act_press_toggle_checkbox", suite, backend, t09_act_toggle_checkbox))

    # 10. act_press_appears_already_still_dispatches (Red-Team #4)
    async def t10_appears_still_dispatches(ctx: CheckContext) -> None:
        save_ref = state.refs.get("save")
        if not ctx.check(bool(state.target_token and save_ref), "Missing target token or save ref"):
            return
        # Ensure status is ALREADY "Saved" before calling act(press Save, expect={"appears":{"name":"Saved"}})
        if win32_control_text(state.win_fixture.controls["status_label"]) != "Saved":
            win32_trigger_fixture_button(state.win_fixture.hwnd, 1001)
            time.sleep(0.05)
        ctx.check(
            win32_control_text(state.win_fixture.controls["status_label"]) == "Saved",
            "Precondition failed: status label is not 'Saved'",
        )
        resp = await call_tool_parsed(
            session,
            "act",
            {
                "target": state.target_token,
                "action": "press",
                "ref": save_ref,
                "expect": {"appears": {"name": "Saved"}},
                "wait_ms": 1000,
            },
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.check(not resp.is_error, f"act(press Save w/ already-true appears) isError=True: {resp.raw_text[:200]}")
        payload = resp.payload or {}
        ctx.check(
            payload.get("verdict") == "confirmed",
            f"RED-TEAM #4 REGRESSION: expected verdict='confirmed' (NOT 'already'), got {payload.get('verdict')!r}",
        )
        ctx.check(payload.get("via") == "InvokePattern", f"Expected dispatch via='InvokePattern', got {payload.get('via')!r}")
        ctx.check(payload.get("claim_met") is True, f"Expected claim_met=True, got {payload.get('claim_met')!r}")
        ctx.check((payload.get("probes") or 0) > 0, f"Expected probes > 0 (dispatched), got {payload.get('probes')!r}")
        ctx.notes.append(f"verdict={payload.get('verdict')} via={payload.get('via')} probes={payload.get('probes')}")

    results.append(await _run_case("act_press_appears_already_still_dispatches", suite, backend, t10_appears_still_dispatches))

    # 11. act_noop_watchdog_loop_blocked (Red-Team #3)
    async def t11_watchdog_loop_blocked(ctx: CheckContext) -> None:
        noop_ref = state.refs.get("noop")
        if not ctx.check(bool(state.target_token and noop_ref), "Missing target token or noop ref"):
            return
        await _ensure_status_ready(session, state)
        await _refresh_win32_refs(session, state)
        noop_ref = state.refs.get("noop")
        assert noop_ref is not None

        r1 = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "press", "ref": noop_ref, "wait_ms": 400},
            timeout_s=state.timeout_s,
        )
        ctx.check(not r1.is_error, f"No-op press #1 failed: {r1.raw_text[:180]}")
        p1 = r1.payload or {}
        ctx.check(p1.get("verdict") == "unchanged", f"No-op #1 verdict={p1.get('verdict')!r}, expected 'unchanged'")
        w1 = p1.get("watch") or {}
        ctx.check(w1.get("strikes") == 1, f"No-op #1 watch.strikes={w1.get('strikes')!r}, expected 1")

        r2 = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "press", "ref": noop_ref, "wait_ms": 400},
            timeout_s=state.timeout_s,
        )
        ctx.check(not r2.is_error, f"No-op press #2 failed: {r2.raw_text[:180]}")
        p2 = r2.payload or {}
        ctx.check(p2.get("verdict") == "unchanged", f"No-op #2 verdict={p2.get('verdict')!r}, expected 'unchanged'")
        w2 = p2.get("watch") or {}
        ctx.check(w2.get("strikes") == 2, f"No-op #2 watch.strikes={w2.get('strikes')!r}, expected 2")
        ctx.check(w2.get("blocked") is True, f"No-op #2 watch.blocked={w2.get('blocked')!r}, expected True")

        r3 = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "press", "ref": noop_ref, "wait_ms": 400},
            timeout_s=state.timeout_s,
        )
        ctx.check(r3.is_error is True, f"No-op #3 must be refused (isError=True), got isError={r3.is_error!r}")
        ctx.check(
            r3.error_code == "LOOP_BLOCKED",
            f"RED-TEAM #3 REGRESSION: expected LOOP_BLOCKED, got {r3.error_code!r} (raw={r3.raw_text[:180]})",
        )
        ctx.check(
            isinstance(r3.fresh, dict) and bool(r3.fresh.get("nodes")),
            "LOOP_BLOCKED refusal missing fresh observation nodes",
        )
        ctx.notes.append(f"s1={w1.get('strikes')} s2={w2.get('strikes')} s3={r3.error_code}")

    results.append(await _run_case("act_noop_watchdog_loop_blocked", suite, backend, t11_watchdog_loop_blocked))

    # 12. act_forbidden_chords_rejected
    async def t12_forbidden_chords(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Missing target token"):
            return
        chords = ("alt+f4", "ctrl+shift+esc", "alt+tab", "win+r")
        was_fg = win32_is_foreground(state.win_fixture.hwnd)
        for chord in chords:
            resp = await call_tool_parsed(
                session,
                "act",
                {
                    "target": state.target_token,
                    "action": "keys",
                    "keys": chord,
                    "foreground": True,
                    "wait_ms": 150,
                },
                timeout_s=state.timeout_s,
            )
            ctx.check(resp.is_error is True, f"Forbidden chord {chord!r} was NOT refused!")
            ctx.check(
                resp.error_code == "BAD_ARGS",
                f"Forbidden chord {chord!r}: expected BAD_ARGS, got {resp.error_code!r} ({resp.raw_text[:140]})",
            )
            ctx.check(win32_is_window(state.win_fixture.hwnd), f"Fixture window closed after forbidden chord {chord!r}!")
            if not was_fg:
                ctx.check(
                    not win32_is_foreground(state.win_fixture.hwnd),
                    f"Fixture window was activated BEFORE rejecting forbidden chord {chord!r}!",
                )
        ctx.notes.append(f"rejected={len(chords)}/{len(chords)} chords before activation")

    results.append(await _run_case("act_forbidden_chords_rejected", suite, backend, t12_forbidden_chords))

    # 13. act_stale_ref_returns_fresh
    async def t13_stale_ref(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Missing target token"):
            return
        resp = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "press", "ref": "e999"},
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.check(resp.is_error is True, f"Stale ref e999 must return isError=True, got {resp.is_error!r}")
        ctx.check(
            resp.error_code == "REF_STALE",
            f"Expected error.code='REF_STALE', got {resp.error_code!r} (raw={resp.raw_text[:180]})",
        )
        fresh = resp.fresh
        ctx.check(isinstance(fresh, dict), "REF_STALE response missing 'fresh' payload object")
        if isinstance(fresh, dict):
            ctx.check(fresh.get("ok") is True, f"REF_STALE fresh.ok != True: {fresh.get('ok')!r}")
            nodes = fresh.get("nodes")
            ctx.check(isinstance(nodes, list) and len(nodes) > 0, "REF_STALE fresh.nodes missing or empty")
        ctx.notes.append(f"code={resp.error_code} fresh_nodes={len((fresh or {}).get('nodes') or [])}")

    results.append(await _run_case("act_stale_ref_returns_fresh", suite, backend, t13_stale_ref))

    # 14. look_zoom_and_click_tk
    async def t14_tk_zoom_click(ctx: CheckContext) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"bcu-parity-tk-{backend}-"))
        state_file = tmp_dir / "tk_state.json"
        tk_title = f"BCU Parity Tk {backend} {state.run_id}"
        tk_fix = JobBoundFixture(
            TK_FIXTURE,
            state.python_exe,
            timeout_s=min(state.fixture_timeout_s, 45.0),
            title=tk_title,
            extra_args=("--state-file", str(state_file)),
        )
        try:
            tk_info = tk_fix.start(ready_timeout_s=15.0)
            targets_resp = await call_tool_parsed(session, "targets", {}, timeout_s=state.timeout_s)
            ctx.check(not targets_resp.is_error, f"targets() failed for Tk fixture: {targets_resp.raw_text[:180]}")
            rows = [
                row for row in ((targets_resp.payload or {}).get("windows") or [])
                if isinstance(row, dict)
                and row.get("pid") == tk_fix.pid
                and row.get("title") == tk_title
            ]
            if not ctx.check(len(rows) == 1, f"Expected 1 Tk target matching pid={tk_fix.pid}, found {len(rows)}"):
                return
            tk_token = rows[0]["target"]

            look_resp = await call_tool_parsed(
                session,
                "look",
                {"target": tk_token, "image": "always"},
                timeout_s=state.timeout_s,
            )
            ctx.check(not look_resp.is_error, f"Tk look(always) failed: {look_resp.raw_text[:200]}")
            base_img, err = decode_png(look_resp.image_bytes)
            if not ctx.check(base_img is not None, f"Tk look(always) PNG decode failed: {err}"):
                return
            assert base_img is not None
            base_view = ((look_resp.payload or {}).get("image") or {}).get("view")
            if not ctx.check(isinstance(base_view, dict), "Tk look(always) missing image.view"):
                return
            ctx.metrics["base_image_size"] = list(base_img.size)

            # Zoom around the "advance" hotspot center
            adv_sx, adv_sy = (int(v) for v in tk_info["hotspot_centers"]["advance"])
            pt = view_to_image(base_view, adv_sx, adv_sy)
            if not ctx.check(pt is not None, f"Could not map Tk advance center {(adv_sx, adv_sy)} into base view"):
                return
            assert pt is not None
            bw, bh = 120, 80
            iw, ih = int(base_view["image_size"][0]), int(base_view["image_size"][1])
            left = min(max(0, pt[0] - bw // 2), max(0, iw - bw))
            top = min(max(0, pt[1] - bh // 2), max(0, ih - bh))
            zoom_resp = await call_tool_parsed(
                session,
                "look",
                {
                    "target": tk_token,
                    "zoom": {"view": base_view["id"], "box": [left, top, bw, bh], "scale": 2},
                },
                timeout_s=state.timeout_s,
            )
            ctx.check(not zoom_resp.is_error, f"Tk look(zoom) failed: {zoom_resp.raw_text[:200]}")
            zoom_img, zerr = decode_png(zoom_resp.image_bytes)
            if not ctx.check(zoom_img is not None, f"Tk zoom PNG decode failed: {zerr}"):
                return
            assert zoom_img is not None
            zoom_payload = zoom_resp.payload or {}
            zoom_view = zoom_payload.get("view")
            if not ctx.check(isinstance(zoom_view, dict), f"Tk zoom response missing 'view': {zoom_payload!r}"):
                return
            ctx.check(zoom_view.get("label") == "zoom", f"Expected view.label='zoom', got {zoom_view.get('label')!r}")
            ctx.check(
                list(zoom_img.size) == zoom_view.get("image_size"),
                f"Zoom PNG size {list(zoom_img.size)} != view.image_size {zoom_view.get('image_size')}",
            )
            ctx.check(
                list(zoom_img.size) == [bw * 2, bh * 2],
                f"Expected zoom PNG size {[bw * 2, bh * 2]}, got {list(zoom_img.size)}",
            )
            ctx.metrics["zoom_image_size"] = list(zoom_img.size)

            # Verify zoom coordinate mapping & exact Tk Advance green fill pixel (34, 197, 94) inside zoom PNG
            zpt = view_to_image(zoom_view, adv_sx, adv_sy - 30)
            if ctx.check(zpt is not None, "Could not map Tk advance fill point into zoom view"):
                assert zpt is not None
                px = zoom_img.getpixel(zpt)
                ctx.check(
                    px == (34, 197, 94),
                    f"Zoom pixel at advance fill {zpt} was {px}, expected (34, 197, 94)",
                )
            # Also verify foreground-gate safety: clicking without foreground=True must refuse NEEDS_FOREGROUND
            zcenter = view_to_image(zoom_view, adv_sx, adv_sy)
            if ctx.check(zcenter is not None, "Could not map Tk advance center into zoom view"):
                assert zcenter is not None
                if not win32_is_foreground(tk_fix.hwnd):
                    gated = await call_tool_parsed(
                        session,
                        "act",
                        {
                            "target": tk_token,
                            "action": "click",
                            "at": {"view": zoom_view["id"], "x": zcenter[0], "y": zcenter[1]},
                            "foreground": False,
                            "wait_ms": 200,
                        },
                        timeout_s=state.timeout_s,
                    )
                    ctx.check(
                        gated.is_error is True and gated.error_code == "NEEDS_FOREGROUND",
                        f"Expected NEEDS_FOREGROUND on background Tk click, got isError={gated.is_error} code={gated.error_code!r}",
                    )
            ctx.notes.append(f"base={base_img.size[0]}x{base_img.size[1]} zoom={zoom_img.size[0]}x{zoom_img.size[1]} pixel_ok=True")
        finally:
            state.cleanup_reports.append(tk_fix.stop())
            try:
                if state_file.exists():
                    state_file.unlink()
                tmp_dir.rmdir()
            except OSError:
                pass

    results.append(await _run_case("look_zoom_and_click_tk", suite, backend, t14_tk_zoom_click))

    return results


# ---------- Blood-Exclusive New Capabilities Suite (15..23) ----------


async def run_blood_exclusive_suite(
    session: ClientSession,
    state: RunState,
) -> list[TestCaseResult]:
    results: list[TestCaseResult] = []
    backend = "blood"
    suite = "blood_exclusive"

    # Refresh refs on our live win32_window fixture before running Blood-exclusive tests
    await _ensure_status_ready(session, state)
    await _refresh_win32_refs(session, state)

    # 15. look_filter_actionable
    async def t15_look_filter(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Missing target token"):
            return
        full = await call_tool_parsed(
            session,
            "look",
            {"target": state.target_token, "image": "never"},
            timeout_s=state.timeout_s,
        )
        filtered = await call_tool_parsed(
            session,
            "look",
            {
                "target": state.target_token,
                "image": "never",
                "filter": {"role": "Button", "actionable_only": True},
            },
            timeout_s=state.timeout_s,
        )
        ctx.check(not full.is_error, f"Full look failed: {full.raw_text[:180]}")
        ctx.check(not filtered.is_error, f"Filtered look failed: {filtered.raw_text[:180]}")
        fnodes = (filtered.payload or {}).get("nodes")
        full_nodes = (full.payload or {}).get("nodes") or []
        if not ctx.check(isinstance(fnodes, list) and len(fnodes) > 0, f"Filtered look returned no nodes: {fnodes!r}"):
            return
        for node in fnodes:
            role = str(node.get("role", ""))
            actions = node.get("actions") or []
            ctx.check(role.casefold() == "button", f"Non-Button node leaked through filter: {node!r}")
            ctx.check(len(actions) > 0, f"Non-actionable node leaked through filter: {node!r}")
        ctx.check(
            filtered.payload_bytes < full.payload_bytes,
            f"Filtered payload ({filtered.payload_bytes}B) not smaller than full ({full.payload_bytes}B)",
        )
        ctx.metrics["full_bytes"] = full.payload_bytes
        ctx.metrics["filtered_bytes"] = filtered.payload_bytes
        ctx.metrics["full_nodes"] = len(full_nodes)
        ctx.metrics["filtered_nodes"] = len(fnodes)
        reduction_pct = round((1.0 - filtered.payload_bytes / max(1, full.payload_bytes)) * 100.0, 1)
        ctx.metrics["byte_reduction_pct"] = reduction_pct
        ctx.notes.append(f"nodes={len(fnodes)}/{len(full_nodes)} bytes={filtered.payload_bytes}/{full.payload_bytes} (-{reduction_pct}%)")

    results.append(await _run_case("look_filter_actionable", suite, backend, t15_look_filter))

    # 16. look_diff_only
    async def t16_look_diff_only(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Missing target token"):
            return
        await _ensure_status_ready(session, state)
        base = await call_tool_parsed(
            session,
            "look",
            {"target": state.target_token, "image": "never"},
            timeout_s=state.timeout_s,
        )
        ctx.check(not base.is_error, f"Baseline look failed: {base.raw_text[:180]}")

        # Call diff_only with NO UI change -> empty delta & tiny payload
        empty_diff = await call_tool_parsed(
            session,
            "look",
            {"target": state.target_token, "image": "never", "diff_only": True},
            timeout_s=state.timeout_s,
        )
        ctx.check(not empty_diff.is_error, f"diff_only (unchanged) failed: {empty_diff.raw_text[:180]}")
        ep = empty_diff.payload or {}
        ctx.check(ep.get("ok") is True, "diff_only (unchanged) ok != True")
        delta0 = ep.get("delta")
        if ctx.check(isinstance(delta0, dict), f"diff_only missing 'delta' object: {ep!r}"):
            assert isinstance(delta0, dict)
            ctx.check(delta0.get("added") == [], f"Expected empty delta.added, got {delta0.get('added')!r}")
            ctx.check(delta0.get("removed") == [], f"Expected empty delta.removed, got {delta0.get('removed')!r}")
            ctx.check(delta0.get("changed") == [], f"Expected empty delta.changed, got {delta0.get('changed')!r}")
        ctx.check(
            empty_diff.payload_bytes < base.payload_bytes,
            f"diff_only empty payload ({empty_diff.payload_bytes}B) not smaller than full ({base.payload_bytes}B)",
        )

        # Trigger Save directly in the fixture so the state changes between two look calls
        win32_trigger_fixture_button(state.win_fixture.hwnd, 1001)
        deadline = time.monotonic() + 1.0
        while win32_control_text(state.win_fixture.controls["status_label"]) != "Saved" and time.monotonic() < deadline:
            time.sleep(0.01)

        changed_diff = await call_tool_parsed(
            session,
            "look",
            {"target": state.target_token, "image": "never", "diff_only": True},
            timeout_s=state.timeout_s,
        )
        ctx.check(not changed_diff.is_error, f"diff_only (after Save) failed: {changed_diff.raw_text[:180]}")
        cp = changed_diff.payload or {}
        ctx.check(cp.get("ok") is True, "diff_only (after Save) ok != True")
        delta1 = cp.get("delta")
        if ctx.check(isinstance(delta1, dict), f"diff_only (after Save) missing 'delta': {cp!r}"):
            assert isinstance(delta1, dict)
            added = delta1.get("added") or []
            changed = delta1.get("changed") or []
            removed = delta1.get("removed") or []
            total_changes = len(added) + len(changed)
            ctx.check(
                total_changes >= 1,
                f"Expected changed status node in delta after Save, got empty delta: {delta1!r}",
            )
            full_count = len((base.payload or {}).get("nodes") or [])
            ctx.check(
                total_changes <= max(3, full_count // 2),
                f"diff_only returned too many nodes ({total_changes}/{full_count}): {delta1!r}",
            )
            ctx.metrics["delta_changed_count"] = len(changed)
            ctx.metrics["delta_added_count"] = len(added)
            ctx.metrics["delta_removed_count"] = len(removed)
        ctx.metrics["full_bytes"] = base.payload_bytes
        ctx.metrics["diff_empty_bytes"] = empty_diff.payload_bytes
        ctx.metrics["diff_changed_bytes"] = changed_diff.payload_bytes
        ctx.notes.append(f"full={base.payload_bytes}B empty={empty_diff.payload_bytes}B changed={changed_diff.payload_bytes}B")

    results.append(await _run_case("look_diff_only", suite, backend, t16_look_diff_only))

    # 17. look_som_overlay
    async def t17_look_som(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Missing target token"):
            return
        plain = await call_tool_parsed(
            session,
            "look",
            {"target": state.target_token, "image": "always", "som": False},
            timeout_s=state.timeout_s,
        )
        som = await call_tool_parsed(
            session,
            "look",
            {"target": state.target_token, "image": "always", "som": True},
            timeout_s=state.timeout_s,
        )
        ctx.check(not som.is_error, f"look(som=True) failed: {som.raw_text[:200]}")
        img, err = decode_png(som.image_bytes)
        ctx.check(img is not None, f"look(som=True) PNG decode failed: {err}")
        payload = som.payload or {}
        ctx.check(payload.get("ok") is True, "look(som=True) ok != True")
        som_map = payload.get("som_map")
        if ctx.check(isinstance(som_map, list) and len(som_map) > 0, f"Missing/empty som_map: {som_map!r}"):
            assert isinstance(som_map, list)
            marks_seen: set[int] = set()
            refs_seen: set[str] = set()
            for entry in som_map:
                if not isinstance(entry, dict):
                    ctx.fail(f"som_map entry not an object: {entry!r}")
                    continue
                mark = entry.get("mark")
                ref = entry.get("ref")
                box = entry.get("box") or entry.get("rect")
                ctx.check(isinstance(mark, int) and mark >= 1, f"Invalid som_map mark: {entry!r}")
                ctx.check(isinstance(ref, str) and ref.startswith("e"), f"Invalid som_map ref: {entry!r}")
                ctx.check(isinstance(box, list) and len(box) == 4, f"Invalid som_map box: {entry!r}")
                if isinstance(mark, int):
                    marks_seen.add(mark)
                if isinstance(ref, str):
                    refs_seen.add(ref)
            ctx.check(len(marks_seen) == len(som_map), "Duplicate mark numbers in som_map")
            if state.refs.get("save"):
                ctx.check(state.refs["save"] in refs_seen, f"Save ref {state.refs['save']!r} not in som_map refs")
            ctx.metrics["som_mark_count"] = len(som_map)
        if not plain.is_error and plain.image_bytes and som.image_bytes:
            ctx.check(
                som.image_bytes != plain.image_bytes,
                "SoM PNG bytes are identical to plain PNG — badges were not rendered!",
            )
        ctx.notes.append(f"som_marks={len(som_map) if isinstance(som_map, list) else 0} png_bytes={len(som.image_bytes or b'')}")

    results.append(await _run_case("look_som_overlay", suite, backend, t17_look_som))

    # 18. act_wait_for_delayed
    async def t18_wait_for_delayed(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Missing target token"):
            return
        await _ensure_status_ready(session, state)
        await _refresh_win32_refs(session, state)
        delayed_ref = state.refs.get("delayed")
        if not ctx.check(bool(delayed_ref), "Missing 'Delayed save' ref"):
            return
        # Press Delayed save with short wait_ms so it returns while timer (350ms) is still in flight
        press_resp = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "press", "ref": delayed_ref, "wait_ms": 120},
            timeout_s=state.timeout_s,
        )
        ctx.check(not press_resp.is_error, f"Pressing Delayed save failed: {press_resp.raw_text[:180]}")

        wait_resp = await call_tool_parsed(
            session,
            "act",
            {
                "target": state.target_token,
                "action": "wait_for",
                "expect": {"appears": {"name": "Saved after delay"}},
                "wait_ms": 2000,
            },
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = wait_resp.elapsed_ms
        ctx.check(not wait_resp.is_error, f"act(wait_for) returned isError=True: {wait_resp.raw_text[:200]}")
        wp = wait_resp.payload or {}
        ctx.check(wp.get("ok") is True, "act(wait_for) ok != True")
        ctx.check(wp.get("verdict") == "confirmed", f"Expected verdict='confirmed', got {wp.get('verdict')!r}")
        ctx.check(wp.get("claim_met") is True, f"Expected claim_met=True, got {wp.get('claim_met')!r}")
        actual = win32_control_text(state.win_fixture.controls["status_label"])
        ctx.check(actual == "Saved after delay", f"Win32 status mismatch: got {actual!r}")
        ctx.notes.append(f"verdict={wp.get('verdict')} elapsed_ms={wp.get('elapsed_ms')} win32={actual!r}")

    results.append(await _run_case("act_wait_for_delayed", suite, backend, t18_wait_for_delayed))

    # 19. act_window_move_resize
    async def t19_window_move_resize(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Missing target token"):
            return
        before = win32_window_rect(state.win_fixture.hwnd)
        move_resp = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "window", "op": "move", "x": 160, "y": 140},
            timeout_s=state.timeout_s,
        )
        ctx.check(not move_resp.is_error, f"act(window move) failed: {move_resp.raw_text[:200]}")
        mp = move_resp.payload or {}
        ctx.check(mp.get("ok") is True, "act(window move) ok != True")
        after_move = win32_window_rect(state.win_fixture.hwnd)
        ctx.check(
            after_move[0] == 160 and after_move[1] == 140,
            f"Win32 bounds after move={after_move}, expected x=160, y=140",
        )

        resize_resp = await call_tool_parsed(
            session,
            "act",
            {"target": state.target_token, "action": "window", "op": "resize", "width": 700, "height": 540},
            timeout_s=state.timeout_s,
        )
        ctx.check(not resize_resp.is_error, f"act(window resize) failed: {resize_resp.raw_text[:200]}")
        rp = resize_resp.payload or {}
        ctx.check(rp.get("ok") is True, "act(window resize) ok != True")
        after_resize = win32_window_rect(state.win_fixture.hwnd)
        ctx.check(
            after_resize[2] == 700 and after_resize[3] == 540,
            f"Win32 bounds after resize={after_resize}, expected w=700, h=540",
        )
        ctx.metrics["before_bounds"] = before
        ctx.metrics["after_move_bounds"] = after_move
        ctx.metrics["after_resize_bounds"] = after_resize
        ctx.notes.append(f"{before} -> move {after_move} -> resize {after_resize}")

    results.append(await _run_case("act_window_move_resize", suite, backend, t19_window_move_resize))

    # 20. batch_multi_step_form
    async def t20_batch_form(ctx: CheckContext) -> None:
        if not ctx.check(state.target_token is not None, "Missing target token"):
            return
        await _ensure_status_ready(session, state)
        await _refresh_win32_refs(session, state)
        name_ref = state.refs.get("name_edit")
        cb_ref = state.refs.get("checkbox")
        save_ref = state.refs.get("save")
        if not ctx.check(bool(name_ref and cb_ref and save_ref), "Missing refs for batch form test"):
            return
        expected_checked = not win32_checkbox_checked(state.win_fixture.controls["enable_check"])
        batch_text = f"batch-blood-{state.run_id}"
        resp = await call_tool_parsed(
            session,
            "batch",
            {
                "target": state.target_token,
                "stop_on_fail": True,
                "compact": True,
                "steps": [
                    {"action": "set", "ref": name_ref, "text": batch_text},
                    {"action": "press", "ref": cb_ref},
                    {"action": "press", "ref": save_ref, "expect": {"appears": {"role": "Text", "name": "Saved"}}},
                ],
            },
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.metrics["payload_bytes"] = resp.payload_bytes
        ctx.check(not resp.is_error, f"batch returned isError=True: {resp.raw_text[:240]}")
        payload = resp.payload or {}
        ctx.check(payload.get("ok") is True, f"batch ok != True: {payload.get('ok')!r}")
        steps = payload.get("steps")
        if ctx.check(isinstance(steps, list) and len(steps) == 3, f"Expected 3 batch step results, got {steps!r}"):
            assert isinstance(steps, list)
            for idx, step in enumerate(steps):
                verdict = step.get("verdict") if isinstance(step, dict) else None
                ctx.check(
                    verdict in {"confirmed", "changed"},
                    f"Batch step {idx} verdict={verdict!r} (expected confirmed/changed): {step!r}",
                )
        actual_name = win32_control_text(state.win_fixture.controls["name_edit"])
        actual_checked = win32_checkbox_checked(state.win_fixture.controls["enable_check"])
        actual_status = win32_control_text(state.win_fixture.controls["status_label"])
        ctx.check(actual_name == batch_text, f"Win32 name_edit={actual_name!r}, expected {batch_text!r}")
        ctx.check(actual_checked is expected_checked, f"Win32 checkbox={actual_checked!r}, expected {expected_checked!r}")
        ctx.check(actual_status == "Saved", f"Win32 status={actual_status!r}, expected 'Saved'")
        ctx.notes.append(f"3 steps in 1 round-trip ({resp.elapsed_ms:.1f}ms, {resp.payload_bytes}B)")

    results.append(await _run_case("batch_multi_step_form", suite, backend, t20_batch_form))

    # 21. clipboard_roundtrip
    async def t21_clipboard(ctx: CheckContext) -> None:
        had_text, orig_text = win32_clipboard_snapshot()
        marker = f"bcu-blood-test-{state.run_id}"
        try:
            set_resp = await call_tool_parsed(
                session,
                "clipboard",
                {"op": "set", "text": marker},
                timeout_s=state.timeout_s,
            )
            ctx.check(not set_resp.is_error, f"clipboard(set) failed: {set_resp.raw_text[:180]}")
            ctx.check((set_resp.payload or {}).get("ok") is True, "clipboard(set) ok != True")

            get_resp = await call_tool_parsed(
                session,
                "clipboard",
                {"op": "get"},
                timeout_s=state.timeout_s,
            )
            ctx.check(not get_resp.is_error, f"clipboard(get) failed: {get_resp.raw_text[:180]}")
            gp = get_resp.payload or {}
            ctx.check(gp.get("ok") is True, "clipboard(get) ok != True")
            got_text = gp.get("text")
            ctx.check(got_text == marker, f"clipboard(get) mismatch: got {got_text!r}, expected {marker!r}")
            ctx.notes.append(f"roundtrip match={got_text == marker} (restored original clipboard)")
        finally:
            win32_clipboard_restore(had_text, orig_text)

    results.append(await _run_case("clipboard_roundtrip", suite, backend, t21_clipboard))

    # 22. shell_bounded_exec
    async def t22_shell(ctx: CheckContext) -> None:
        resp = await call_tool_parsed(
            session,
            "shell",
            {"command": "echo blood-shell-ok", "timeout_ms": 5000},
            timeout_s=state.timeout_s,
        )
        ctx.metrics["elapsed_ms"] = resp.elapsed_ms
        ctx.check(not resp.is_error, f"shell() returned isError=True: {resp.raw_text[:200]}")
        payload = resp.payload or {}
        ctx.check(payload.get("ok") is True, f"shell ok != True: {payload.get('ok')!r}")
        ctx.check(payload.get("exit_code") == 0, f"shell exit_code={payload.get('exit_code')!r}, expected 0")
        stdout = str(payload.get("stdout") or "")
        ctx.check("blood-shell-ok" in stdout, f"shell stdout missing 'blood-shell-ok': {stdout!r}")
        ctx.check(payload.get("timed_out") is False, f"shell timed_out={payload.get('timed_out')!r}, expected False")
        ctx.notes.append(f"exit=0 stdout={stdout.strip()!r}")

    results.append(await _run_case("shell_bounded_exec", suite, backend, t22_shell))

    # 23. launch_and_register
    async def t23_launch(ctx: CheckContext) -> None:
        launch_title = f"BCU Blood Launch Test {state.run_id}"
        launched_pid = 0
        launched_hwnd = 0
        launched_target: str | None = None
        try:
            resp = await call_tool_parsed(
                session,
                "launch",
                {
                    "command": state.python_exe,
                    "args": [str(WIN32_FIXTURE), "--timeout", "15", "--title", launch_title],
                    "cwd": str(ROOT),
                    "wait_window_ms": 5000,
                },
                timeout_s=state.timeout_s,
            )
            ctx.metrics["elapsed_ms"] = resp.elapsed_ms
            ctx.check(not resp.is_error, f"launch() returned isError=True: {resp.raw_text[:200]}")
            payload = resp.payload or {}
            ctx.check(payload.get("ok") is True, f"launch ok != True: {payload.get('ok')!r}")
            pid = payload.get("pid")
            ctx.check(isinstance(pid, int) and pid > 0, f"Invalid launched pid: {pid!r}")
            if isinstance(pid, int):
                launched_pid = pid
            hwnd = payload.get("hwnd")
            if isinstance(hwnd, int):
                launched_hwnd = hwnd
            target = payload.get("target")
            ctx.check(
                isinstance(target, str) and target.startswith("t"),
                f"launch() did not auto-register target token: {payload!r}",
            )
            if isinstance(target, str):
                launched_target = target
                look_resp = await call_tool_parsed(
                    session,
                    "look",
                    {"target": target, "image": "never"},
                    timeout_s=state.timeout_s,
                )
                ctx.check(not look_resp.is_error, f"look() on launched target failed: {look_resp.raw_text[:180]}")
                lp = look_resp.payload or {}
                ctx.check(
                    lp.get("title") == launch_title,
                    f"Launched target title mismatch: got {lp.get('title')!r}, expected {launch_title!r}",
                )
                # Close via Blood's window management action
                close_resp = await call_tool_parsed(
                    session,
                    "act",
                    {"target": target, "action": "window", "op": "close"},
                    timeout_s=state.timeout_s,
                )
                ctx.check(not close_resp.is_error, f"Closing launched window failed: {close_resp.raw_text[:180]}")
            ctx.notes.append(f"pid={launched_pid} target={launched_target}")
        finally:
            if launched_hwnd and win32_is_window(launched_hwnd):
                _user32.PostMessageW(launched_hwnd, _WM_CLOSE, 0, 0)
            if launched_pid:
                deadline = time.monotonic() + 2.0
                while pid_alive(launched_pid) and time.monotonic() < deadline:
                    time.sleep(0.03)
                if pid_alive(launched_pid):
                    terminate_pid(launched_pid)
                    deadline2 = time.monotonic() + 1.5
                    while pid_alive(launched_pid) and time.monotonic() < deadline2:
                        time.sleep(0.03)
                ctx.check(not pid_alive(launched_pid), f"Launched process pid={launched_pid} still alive after cleanup")

    results.append(await _run_case("launch_and_register", suite, backend, t23_launch))

    return results


# ---------- Backend orchestrator ----------


async def run_backend(
    backend: str,
    *,
    blood_exe: Path,
    python_exe: str,
    run_id: str,
    timeout_s: float,
    fixture_timeout_s: float,
    run_exclusive: bool,
) -> tuple[list[TestCaseResult], list[TestCaseResult], list[dict[str, Any]], str | None]:
    """Run one backend end-to-end against its own isolated Job-bound fixture."""
    if backend == "blood" and not blood_exe.is_file():
        return [], [], [], f"Blood binary not found: {blood_exe}"

    win_title = f"BCU Parity Win32 {backend} {run_id}"
    win_fix = JobBoundFixture(
        WIN32_FIXTURE,
        python_exe,
        timeout_s=fixture_timeout_s,
        title=win_title,
    )
    cleanup_reports: list[dict[str, Any]] = []
    shared_results: list[TestCaseResult] = []
    exclusive_results: list[TestCaseResult] = []
    fatal_error: str | None = None

    try:
        win_fix.start(ready_timeout_s=20.0)
        state = RunState(
            backend=backend,
            run_id=run_id,
            python_exe=python_exe,
            timeout_s=timeout_s,
            fixture_timeout_s=fixture_timeout_s,
            win_fixture=win_fix,
            cleanup_reports=cleanup_reports,
        )
        params = _server_params(backend, blood_exe, python_exe)
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=timeout_s,
            ) as session:
                shared_results = await run_shared_suite(session, state)
                if run_exclusive and backend == "blood":
                    exclusive_results = await run_blood_exclusive_suite(session, state)
    except Exception as exc:
        fatal_error = f"{type(exc).__name__}: {exc}"
    finally:
        cleanup_reports.append(win_fix.stop())

    return shared_results, exclusive_results, cleanup_reports, fatal_error


# ---------- Aggregation, reporting & CLI ----------


def _summarize_cases(cases: Sequence[TestCaseResult]) -> dict[str, Any]:
    total = len(cases)
    passed = sum(1 for c in cases if c.status == "PASS")
    failed = sum(1 for c in cases if c.status == "FAIL")
    errors = sum(1 for c in cases if c.status == "ERROR")
    skipped = sum(1 for c in cases if c.status == "SKIP")
    mistakes = sum(len(c.mistakes) for c in cases)
    rate = round((passed / total) * 100.0, 2) if total else 0.0
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "mistakes": mistakes,
        "pass_rate_pct": rate,
    }


def _find_parity_mismatches(
    blood_cases: Sequence[TestCaseResult],
    python_cases: Sequence[TestCaseResult],
) -> list[dict[str, Any]]:
    by_id_b = {c.id: c for c in blood_cases}
    by_id_p = {c.id: c for c in python_cases}
    mismatches: list[dict[str, Any]] = []
    for cid in dict.fromkeys([c.id for c in python_cases] + [c.id for c in blood_cases]):
        cb = by_id_b.get(cid)
        cp = by_id_p.get(cid)
        sb = cb.status if cb else "MISSING"
        sp = cp.status if cp else "MISSING"
        if sb != sp:
            mismatches.append(
                {
                    "id": cid,
                    "blood_status": sb,
                    "python_status": sp,
                    "blood_mistakes": cb.mistakes if cb else [],
                    "python_mistakes": cp.mistakes if cp else [],
                }
            )
    return mismatches


def _print_summary_table(
    shared_blood: Sequence[TestCaseResult],
    shared_python: Sequence[TestCaseResult],
    exclusive_blood: Sequence[TestCaseResult],
    summary: dict[str, Any],
    fatal_errors: dict[str, str | None],
) -> None:
    by_id_b = {c.id: c for c in shared_blood}
    by_id_p = {c.id: c for c in shared_python}
    all_shared_ids = list(dict.fromkeys([c.id for c in shared_python] + [c.id for c in shared_blood]))

    print("\n=== Shared Parity & Red-Team Suite (Blood vs Python) ===", flush=True)
    header = f"{'Test ID':<42} | {'Blood':<12} | {'Python':<12} | {'Mistakes (B/P)'}"
    print(header, flush=True)
    print("-" * len(header), flush=True)
    for cid in all_shared_ids:
        cb = by_id_b.get(cid)
        cp = by_id_p.get(cid)
        sb = f"{cb.status} ({cb.elapsed_ms:.0f}ms)" if cb else "-"
        sp = f"{cp.status} ({cp.elapsed_ms:.0f}ms)" if cp else "-"
        mb = len(cb.mistakes) if cb else 0
        mp = len(cp.mistakes) if cp else 0
        print(f"{cid:<42} | {sb:<12} | {sp:<12} | {mb} / {mp}", flush=True)
        if cb and cb.mistakes:
            for m in cb.mistakes:
                print(f"    [blood ] {m}", flush=True)
        if cp and cp.mistakes:
            for m in cp.mistakes:
                print(f"    [python] {m}", flush=True)

    if exclusive_blood:
        print("\n=== Blood-Exclusive New Capabilities Suite ===", flush=True)
        ex_header = f"{'Test ID':<42} | {'Blood':<14} | {'Mistakes'} | {'Detail'}"
        print(ex_header, flush=True)
        print("-" * len(ex_header), flush=True)
        for c in exclusive_blood:
            sb = f"{c.status} ({c.elapsed_ms:.0f}ms)"
            print(f"{c.id:<42} | {sb:<14} | {len(c.mistakes):<8} | {c.detail[:60]}", flush=True)
            for m in c.mistakes:
                print(f"    [blood ] {m}", flush=True)

    print("\n=== Summary Totals ===", flush=True)
    for label, key in (
        ("Shared Parity (Blood) ", ("shared_parity", "blood")),
        ("Shared Parity (Python)", ("shared_parity", "python")),
        ("Blood-Exclusive       ", ("blood_exclusive", "blood")),
        ("Overall Blood         ", ("overall", "blood")),
        ("Overall Python        ", ("overall", "python")),
    ):
        stats = summary[key[0]][key[1]]
        print(
            f"  {label}: {stats['passed']}/{stats['total']} PASS "
            f"(fail={stats['failed']}, err={stats['errors']}, mistakes={stats['mistakes']}, "
            f"rate={stats['pass_rate_pct']}%)",
            flush=True,
        )
    for backend, err in fatal_errors.items():
        if err:
            print(f"  [FATAL {backend}] {err}", flush=True)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Live MCP parity, feature, and red-team test suite comparing Blood vs Python."
    )
    parser.add_argument(
        "--blood",
        type=Path,
        default=DEFAULT_BLOOD,
        help="Path to compiled Blood MCP server binary (default: blood/bcu.exe).",
    )
    parser.add_argument(
        "--python",
        default=str(DEFAULT_PYTHON if DEFAULT_PYTHON.is_file() else Path(sys.executable)),
        help="Python interpreter used for Python MCP server and fixture scripts.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write full structured JSON parity report to this path.",
    )
    parser.add_argument(
        "--only",
        choices=("both", "blood", "python"),
        default="both",
        help="Run both servers (default), only Blood, or only Python.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=25.0,
        help="Per-tool MCP timeout in seconds (default: 25).",
    )
    parser.add_argument(
        "--fixture-timeout",
        type=float,
        default=120.0,
        help="Auto-close safety timeout for spawned fixture windows in seconds (default: 120).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    _enable_dpi_awareness()
    args = _parse_args(argv)
    run_id = uuid.uuid4().hex[:8]
    blood_exe = args.blood.resolve()
    python_exe = str(Path(args.python).resolve())

    shared_python: list[TestCaseResult] = []
    shared_blood: list[TestCaseResult] = []
    exclusive_blood: list[TestCaseResult] = []
    all_cleanup: list[dict[str, Any]] = []
    fatal_errors: dict[str, str | None] = {"blood": None, "python": None}

    print(
        f"[parity] run_id={run_id} mode={args.only} blood={blood_exe} python={python_exe}",
        flush=True,
    )

    if args.only in ("both", "python"):
        print("[parity] Running Python MCP server (14 shared parity & red-team tests)...", flush=True)
        sp, _, clp, ferr = asyncio.run(
            run_backend(
                "python",
                blood_exe=blood_exe,
                python_exe=python_exe,
                run_id=run_id,
                timeout_s=args.timeout,
                fixture_timeout_s=args.fixture_timeout,
                run_exclusive=False,
            )
        )
        shared_python = sp
        all_cleanup.extend(clp)
        fatal_errors["python"] = ferr

    if args.only in ("both", "blood"):
        print("[parity] Running Blood MCP server (14 shared + 9 Blood-exclusive tests)...", flush=True)
        sb, eb, clb, ferr = asyncio.run(
            run_backend(
                "blood",
                blood_exe=blood_exe,
                python_exe=python_exe,
                run_id=run_id,
                timeout_s=args.timeout,
                fixture_timeout_s=args.fixture_timeout,
                run_exclusive=True,
            )
        )
        shared_blood = sb
        exclusive_blood = eb
        all_cleanup.extend(clb)
        fatal_errors["blood"] = ferr

    summary = {
        "shared_parity": {
            "total": max(len(shared_blood), len(shared_python)),
            "blood": _summarize_cases(shared_blood),
            "python": _summarize_cases(shared_python),
            "parity_mismatches": _find_parity_mismatches(shared_blood, shared_python)
            if args.only == "both"
            else [],
        },
        "blood_exclusive": {
            "total": len(exclusive_blood),
            "blood": _summarize_cases(exclusive_blood),
        },
        "overall": {
            "blood": _summarize_cases([*shared_blood, *exclusive_blood]),
            "python": _summarize_cases(shared_python),
        },
    }

    _print_summary_table(shared_blood, shared_python, exclusive_blood, summary, fatal_errors)

    report = {
        "harness": "tools/test_blood_mcp_parity.py",
        "run_id": run_id,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "mode": args.only,
        "host": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
        },
        "servers": {
            "blood": {"command": str(blood_exe), "args": [], "exists": blood_exe.is_file()},
            "python": {"command": python_exe, "args": ["-m", "bettercomputeruse.server"]},
        },
        "fatal_errors": fatal_errors,
        "summary": summary,
        "shared_parity_results": {
            "blood": [asdict(c) for c in shared_blood],
            "python": [asdict(c) for c in shared_python],
        },
        "blood_exclusive_results": [asdict(c) for c in exclusive_blood],
        "cleanup": all_cleanup,
    }

    if args.out is not None:
        out_path = args.out.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"\n[parity] Wrote JSON report to {out_path}", flush=True)

    any_fatal = any(v is not None for v in fatal_errors.values())
    blood_bad = summary["overall"]["blood"]["failed"] + summary["overall"]["blood"]["errors"]
    python_bad = summary["overall"]["python"]["failed"] + summary["overall"]["python"]["errors"]
    if any_fatal:
        return 2
    if blood_bad > 0 or python_bad > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
