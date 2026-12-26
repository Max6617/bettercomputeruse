"""Head-to-head A/B benchmark and comparison harness: Blood (bcu.exe) vs Python.

Run from the repository root:

    .venv\\Scripts\\python.exe tools\\compare_blood_vs_python.py \\
        --blood blood\\bcu.exe \\
        --samples 10 \\
        --out-json artifacts\\blood_vs_python.json \\
        --out-md docs\\BLOOD-COMPARISON.md \\
        --parity-json artifacts\\parity_report.json

Measures real empirical data on the exact same Windows host and live native Win32
fixture (`tests/fixtures/win32_window.py` bound to a Win32 Job Object):
  1. Cold-start + MCP stdio handshake latency (spawn -> initialize -> tools/list -> targets -> shutdown)
  2. Raw Windows backend latency on the exact same live HWND (6 metrics, rotated order)
  3. End-to-end MCP tool latency over stdio JSON-RPC (shared tools, 3-step workflow, Blood smart look)
  4. RAM / memory usage via Win32 GetProcessMemoryInfo (idle + peak over 15 mixed calls)
  5. Code size, compiled/venv disk footprint, and runtime dependency count
  6. Agent ergonomics & token/payload efficiency (exact UTF-8 JSON bytes & bytes/4 est. tokens)
  7. Optional correctness & mistake-rate integration from `--parity-json`
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import json
import math
import os
import platform
import queue
import statistics
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
LEGACY_PY_ROOT = ROOT / "legacy" / "python"
SRC = LEGACY_PY_ROOT / "src"
FIXTURE = LEGACY_PY_ROOT / "tests" / "fixtures" / "win32_window.py"
EXPECTED_SERVER_NAME = "bettercomputeruse"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# ---------------------------------------------------------------------------
# Win32 ctypes helpers (zero third-party dependencies beyond stdlib)
# ---------------------------------------------------------------------------

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_kernel32.GetExitCodeProcess.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

_WM_GETTEXT = 0x000D
_WM_COMMAND = 0x0111
_BM_GETCHECK = 0x00F0
_BN_CLICKED = 0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_VM_READ = 0x0010
_STILL_ACTIVE = 259
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


_kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Process32FirstW.restype = wintypes.BOOL
_kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Process32NextW.restype = wintypes.BOOL


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


_kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
_kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL


def _resolve_get_process_memory_info() -> Any:
    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        fn = psapi.GetProcessMemoryInfo
    except Exception:
        fn = _kernel32.K32GetProcessMemoryInfo
    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX), wintypes.DWORD]
    fn.restype = wintypes.BOOL
    return fn


_GetProcessMemoryInfo = _resolve_get_process_memory_info()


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


def get_process_memory(pid: int) -> dict[str, Any]:
    """Query Win32 GetProcessMemoryInfo (PROCESS_MEMORY_COUNTERS_EX) for a PID."""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ, False, int(pid))
    if not handle:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        err = ctypes.get_last_error()
        raise OSError(err, f"OpenProcess failed for pid={pid} (winerr={err})")
    try:
        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
        ok = _GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(err, f"GetProcessMemoryInfo failed for pid={pid} (winerr={err})")
        mb = 1024.0 * 1024.0
        ws = int(counters.WorkingSetSize)
        pws = int(counters.PeakWorkingSetSize)
        priv = int(counters.PrivateUsage)
        pf = int(counters.PagefileUsage)
        ppf = int(counters.PeakPagefileUsage)
        return {
            "pid": int(pid),
            "working_set_bytes": ws,
            "working_set_mb": round(ws / mb, 3),
            "peak_working_set_bytes": pws,
            "peak_working_set_mb": round(pws / mb, 3),
            "private_bytes": priv,
            "private_mb": round(priv / mb, 3),
            "pagefile_bytes": pf,
            "pagefile_mb": round(pf / mb, 3),
            "peak_pagefile_bytes": ppf,
            "peak_pagefile_mb": round(ppf / mb, 3),
            "page_fault_count": int(counters.PageFaultCount),
        }
    finally:
        _kernel32.CloseHandle(handle)


def process_tree_pids(root_pid: int) -> list[tuple[int, str]]:
    """Return [(pid, exe_name), ...] for root_pid and all living descendant processes.

    Critical on Windows because `.venv\\Scripts\\python.exe` is a thin launcher
    stub that spawns the real Python interpreter as a child process.
    """
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return [(int(root_pid), "")]
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        children: dict[int, list[int]] = {}
        names: dict[int, str] = {}
        if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                pid = int(entry.th32ProcessID)
                ppid = int(entry.th32ParentProcessID)
                names[pid] = entry.szExeFile
                if pid != ppid and pid > 0:
                    children.setdefault(ppid, []).append(pid)
                if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
        seen: set[int] = set()
        order: list[tuple[int, str]] = []
        bfs: list[int] = [int(root_pid)]
        while bfs:
            cur = bfs.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            order.append((cur, names.get(cur, "")))
            for ch in children.get(cur, ()):
                if ch not in seen:
                    bfs.append(ch)
        return order
    finally:
        _kernel32.CloseHandle(snap)


def get_process_tree_memory(root_pid: int) -> dict[str, Any]:
    """Sum Win32 GetProcessMemoryInfo across root_pid and all its descendant processes."""
    tree = process_tree_pids(root_pid)
    per_proc: list[dict[str, Any]] = []
    for pid, exe in tree:
        try:
            m = get_process_memory(pid)
            m["exe"] = exe
            per_proc.append(m)
        except OSError:
            continue
    if not per_proc:
        # Fallback directly to root_pid so caller gets the exact OS error.
        return get_process_memory(root_pid)
    mb = 1024.0 * 1024.0
    ws = sum(p["working_set_bytes"] for p in per_proc)
    pws = sum(p["peak_working_set_bytes"] for p in per_proc)
    priv = sum(p["private_bytes"] for p in per_proc)
    pf = sum(p["pagefile_bytes"] for p in per_proc)
    ppf = sum(p["peak_pagefile_bytes"] for p in per_proc)
    pfaults = sum(p["page_fault_count"] for p in per_proc)
    return {
        "root_pid": int(root_pid),
        "process_count": len(per_proc),
        "pids": [p["pid"] for p in per_proc],
        "working_set_bytes": ws,
        "working_set_mb": round(ws / mb, 3),
        "peak_working_set_bytes": pws,
        "peak_working_set_mb": round(pws / mb, 3),
        "private_bytes": priv,
        "private_mb": round(priv / mb, 3),
        "pagefile_bytes": pf,
        "pagefile_mb": round(pf / mb, 3),
        "peak_pagefile_bytes": ppf,
        "peak_pagefile_mb": round(ppf / mb, 3),
        "page_fault_count": pfaults,
        "per_process": [
            {
                "pid": p["pid"],
                "exe": p.get("exe", ""),
                "working_set_mb": p["working_set_mb"],
                "private_mb": p["private_mb"],
            }
            for p in per_proc
        ],
    }


def control_text(hwnd: int) -> str:
    """Direct cross-process Win32 WM_GETTEXT ground truth."""
    buf = ctypes.create_unicode_buffer(4096)
    copied = _user32.SendMessageW(hwnd, _WM_GETTEXT, 4096, ctypes.cast(buf, ctypes.c_void_p).value)
    if copied <= 0:
        return ""
    return buf.value[: int(copied)]


def checkbox_checked(hwnd: int) -> bool:
    return int(_user32.SendMessageW(hwnd, _BM_GETCHECK, 0, 0)) == 1


def reset_fixture_status_win32(hwnd: int, controls: dict[str, int], timeout_s: float = 2.0) -> None:
    """Untimed deterministic fixture reset using Win32 WM_COMMAND to Reset (id 1006)."""
    status_hwnd = controls["status_label"]
    if control_text(status_hwnd) != "Ready":
        wparam = (_BN_CLICKED << 16) | 1006
        _user32.SendMessageW(hwnd, _WM_COMMAND, wparam, controls["reset_button"])
    deadline = time.perf_counter() + timeout_s
    while control_text(status_hwnd) != "Ready":
        if time.perf_counter() >= deadline:
            raise RuntimeError(
                f"fixture status did not return to 'Ready' within {timeout_s}s "
                f"(is {control_text(status_hwnd)!r})"
            )
        time.sleep(0.002)


def trigger_fixture_save_win32(hwnd: int, controls: dict[str, int], timeout_s: float = 2.0) -> None:
    """Untimed fixture Save trigger using Win32 WM_COMMAND (id 1001) for diff_only testing."""
    status_hwnd = controls["status_label"]
    wparam = (_BN_CLICKED << 16) | 1001
    _user32.SendMessageW(hwnd, _WM_COMMAND, wparam, controls["save_button"])
    deadline = time.perf_counter() + timeout_s
    while control_text(status_hwnd) != "Saved":
        if time.perf_counter() >= deadline:
            raise RuntimeError(
                f"fixture status did not become 'Saved' within {timeout_s}s "
                f"(is {control_text(status_hwnd)!r})"
            )
        time.sleep(0.002)


def attach_kill_on_close_job(proc: subprocess.Popen[Any]) -> tuple[Any, bool, str]:
    """Bind a child subprocess to a Win32 Job Object with KILL_ON_JOB_CLOSE."""
    try:
        import win32job

        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        win32job.AssignProcessToJobObject(job, proc._handle)  # type: ignore[attr-defined]
        return job, True, ""
    except Exception as exc:
        return None, False, f"{type(exc).__name__}: {exc}"


def close_job(job: Any) -> tuple[bool, str | None]:
    if job is None:
        return True, None
    try:
        import win32api

        win32api.CloseHandle(job)
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Statistics & formatting helpers
# ---------------------------------------------------------------------------


def percentile(values: list[float], p: float) -> float:
    if not values:
        raise ValueError("percentile requires at least one value")
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    k = (len(xs) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(xs[int(k)])
    return float(xs[f] + (xs[c] - xs[f]) * (k - f))


@dataclass
class Sample:
    ms: float | None = None
    ok: bool = False
    error: str | None = None
    detail: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


def summarize_samples(samples: list[Sample]) -> dict[str, Any]:
    ok_samples = [s for s in samples if s.ok and s.ms is not None]
    vals = [float(s.ms) for s in ok_samples]
    errors = [s for s in samples if not s.ok]
    out: dict[str, Any] = {
        "attempted": len(samples),
        "ok": len(ok_samples),
        "errors": len(errors),
        "per_run": [
            {
                "run": i + 1,
                "ms": None if s.ms is None else round(float(s.ms), 4),
                "ok": s.ok,
                "error": s.error,
                **({"meta": s.meta} if s.meta else {}),
            }
            for i, s in enumerate(samples)
        ],
    }
    if vals:
        out["median_ms"] = round(statistics.median(vals), 4)
        out["p95_ms"] = round(percentile(vals, 95.0), 4)
        out["mean_ms"] = round(statistics.fmean(vals), 4)
        out["stdev_ms"] = round(statistics.stdev(vals), 4) if len(vals) >= 2 else 0.0
        out["min_ms"] = round(min(vals), 4)
        out["max_ms"] = round(max(vals), 4)
    details = sorted({s.detail for s in ok_samples if s.detail})
    if details:
        out["details"] = details[:3]
    err_msgs = sorted({s.error for s in errors if s.error})
    if err_msgs:
        out["error_messages"] = err_msgs[:5]
    return out


def summarize_values(
    vals: list[float],
    *,
    attempted: int | None = None,
    errors: int = 0,
    per_run_raw: list[dict[str, Any]] | None = None,
    details: list[str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "attempted": len(vals) if attempted is None else attempted,
        "ok": len(vals),
        "errors": errors,
    }
    if per_run_raw is not None:
        out["per_run"] = per_run_raw
    else:
        out["per_run"] = [{"run": i + 1, "ms": round(float(v), 4), "ok": True, "error": None} for i, v in enumerate(vals)]
    if vals:
        out["median_ms"] = round(statistics.median(vals), 4)
        out["p95_ms"] = round(percentile(vals, 95.0), 4)
        out["mean_ms"] = round(statistics.fmean(vals), 4)
        out["stdev_ms"] = round(statistics.stdev(vals), 4) if len(vals) >= 2 else 0.0
        out["min_ms"] = round(min(vals), 4)
        out["max_ms"] = round(max(vals), 4)
    if details:
        out["details"] = details
    return out


def speedup_ratio(py_val: float | None, blood_val: float | None) -> float | None:
    if py_val is None or blood_val is None:
        return None
    if py_val <= 0 or blood_val <= 0:
        return None
    return round(py_val / blood_val, 3)


def pct_reduction(baseline: float | None, candidate: float | None) -> float | None:
    if baseline is None or candidate is None or baseline <= 0:
        return None
    return round((1.0 - (candidate / baseline)) * 100.0, 2)


def est_tokens(byte_count: float | int) -> float:
    return round(float(byte_count) / 4.0, 1)


def host_specs(blood_exe: Path, python_exe: str) -> dict[str, Any]:
    cpu_name = platform.processor() or "unknown"
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        ) as key:
            reg_cpu, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            if isinstance(reg_cpu, str) and reg_cpu.strip():
                cpu_name = reg_cpu.strip()
    except Exception:
        pass

    total_ram_gb: float | None = None
    try:
        ms = MEMORYSTATUSEX()
        ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if _kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            total_ram_gb = round(ms.ullTotalPhys / (1024.0**3), 2)
    except Exception:
        pass

    blood_version = "unavailable"
    if blood_exe.is_file():
        try:
            res = subprocess.run(
                [str(blood_exe), "--version"],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            blood_version = (res.stdout or res.stderr).strip() or f"exit={res.returncode}"
        except Exception as exc:
            blood_version = f"error: {exc}"

    return {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "platform": platform.platform(),
        "os_version": platform.version(),
        "machine": platform.machine(),
        "cpu": cpu_name,
        "logical_cpus": os.cpu_count(),
        "total_ram_gb": total_ram_gb,
        "python_version": sys.version.split()[0],
        "python_executable": python_exe,
        "blood_executable": str(blood_exe),
        "blood_version": blood_version,
        "cwd": str(ROOT),
    }


# ---------------------------------------------------------------------------
# Live Fixture Window (Job Object kill-on-close cleanup)
# ---------------------------------------------------------------------------


class FixtureProcess:
    """Owns one live native Win32 fixture window with Job Object cleanup."""

    def __init__(self, python_exe: str, timeout_s: float, title: str):
        self.python_exe = python_exe
        self.timeout_s = timeout_s
        self.title = title
        self.proc: subprocess.Popen[str] | None = None
        self.info: dict[str, Any] = {}
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._job: Any = None
        self.job_attached = False
        self.job_note = ""

    def _pump(self, stream: Any) -> None:
        try:
            for line in stream:
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def start(self, ready_timeout_s: float = 30.0) -> dict[str, Any]:
        if not FIXTURE.is_file():
            raise RuntimeError(f"fixture script missing: {FIXTURE}")
        cmd = [
            self.python_exe,
            str(FIXTURE),
            "--timeout",
            str(self.timeout_s),
            "--title",
            self.title,
        ]
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._job, self.job_attached, self.job_note = attach_kill_on_close_job(self.proc)
        threading.Thread(target=self._pump, args=(self.proc.stdout,), daemon=True).start()
        deadline = time.monotonic() + ready_timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"fixture did not emit READY within {ready_timeout_s}s")
            try:
                line = self._lines.get(timeout=min(0.25, remaining))
            except queue.Empty:
                code = self.proc.poll()
                if code is not None:
                    raise RuntimeError(f"fixture exited before READY (exit {code}): {self._stderr_tail()}")
                continue
            if line is None:
                raise RuntimeError(f"fixture closed stdout before READY (exit {self.proc.poll()}): {self._stderr_tail()}")
            if line.startswith("READY "):
                self.info = json.loads(line[len("READY ") :])
                return self.info

    def _stderr_tail(self, limit: int = 1000) -> str:
        if self.proc is None or self.proc.stderr is None:
            return ""
        if self.proc.poll() is None:
            return "(running)"
        try:
            return self.proc.stderr.read()[-limit:]
        except Exception:
            return ""

    def stop(self) -> dict[str, Any]:
        report: dict[str, Any] = {
            "pid": self.proc.pid if self.proc is not None else None,
            "started": self.proc is not None,
            "title": self.title,
            "job_object_attached": self.job_attached,
            "cleanup": "not started",
        }
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3.0)
                    report["cleanup"] = "terminate() then wait"
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5.0)
                    report["cleanup"] = "terminate() timed out; kill() then wait"
            else:
                report["cleanup"] = "already exited before stop()"
            report["exit_code"] = self.proc.returncode
            report["alive_after_stop"] = self.proc.poll() is None
            stderr = self._stderr_tail()
            report["stderr_tail"] = stderr.strip()[-500:] if stderr.strip() else ""
        if self._job is not None:
            closed, err = close_job(self._job)
            report["job_closed"] = closed
            if err:
                report["job_close_error"] = err
            self._job = None
        owner_pid = int(self.info.get("pid") or 0)
        if owner_pid:
            report["window_owner_pid"] = owner_pid
            deadline = time.monotonic() + 3.0
            while pid_alive(owner_pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            report["window_owner_alive_after_stop"] = pid_alive(owner_pid)
        return report


# ---------------------------------------------------------------------------
# Direct JSON-RPC 2.0 MCP Stdio Client (exact wire bytes + PID access)
# ---------------------------------------------------------------------------


@dataclass
class ToolCallResult:
    elapsed_ms: float
    is_error: bool
    payload: dict[str, Any]
    text_raw: str
    text_bytes: int
    req_wire_bytes: int
    resp_wire_bytes: int
    image_b64_bytes: int
    image_png_bytes: int
    image_png_valid: bool
    raw_rpc: dict[str, Any]


class McpStdioClient:
    """Direct newline-delimited JSON-RPC 2.0 client over stdio.

    Provides exact raw wire byte counts, low-overhead timing without SDK event-loop
    jitter, and direct access to the server PID for Win32 GetProcessMemoryInfo.
    """

    def __init__(self, label: str, cmd: list[str], env: dict[str, str] | None = None):
        self.label = label
        self.cmd = list(cmd)
        self.env = env
        self.proc: subprocess.Popen[bytes] | None = None
        self._job: Any = None
        self._stdout_q: queue.Queue[bytes | None] = queue.Queue()
        self._stderr_chunks: list[bytes] = []
        self._next_id = 1

    def _pump_stdout(self, stream: Any) -> None:
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                self._stdout_q.put(line)
        finally:
            self._stdout_q.put(None)

    def _pump_stderr(self, stream: Any) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                if sum(len(c) for c in self._stderr_chunks) < 65536:
                    self._stderr_chunks.append(chunk)
        except Exception:
            pass

    def start(self) -> None:
        self.proc = subprocess.Popen(
            self.cmd,
            cwd=str(ROOT),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._job, _, _ = attach_kill_on_close_job(self.proc)
        threading.Thread(target=self._pump_stdout, args=(self.proc.stdout,), daemon=True).start()
        threading.Thread(target=self._pump_stderr, args=(self.proc.stderr,), daemon=True).start()

    @property
    def pid(self) -> int:
        if self.proc is None:
            raise RuntimeError(f"{self.label}: server not started")
        return int(self.proc.pid)

    def stderr_tail(self, limit: int = 800) -> str:
        raw = b"".join(self._stderr_chunks).decode("utf-8", errors="replace").strip()
        return raw[-limit:]

    def _send_raw(self, obj: dict[str, Any]) -> int:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError(f"{self.label}: stdin closed")
        data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()
        return len(data)

    def _recv_for_id(self, expected_id: int, timeout_s: float) -> tuple[dict[str, Any], int]:
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"{self.label}: timed out waiting for JSON-RPC id={expected_id} "
                    f"after {timeout_s}s; stderr={self.stderr_tail()!r}"
                )
            try:
                line = self._stdout_q.get(timeout=min(0.25, remaining))
            except queue.Empty:
                if self.proc is not None and self.proc.poll() is not None:
                    raise RuntimeError(
                        f"{self.label}: exited early (code={self.proc.returncode}) "
                        f"waiting for id={expected_id}; stderr={self.stderr_tail()!r}"
                    )
                continue
            if line is None:
                code = self.proc.poll() if self.proc is not None else None
                raise RuntimeError(
                    f"{self.label}: EOF on stdout (exit={code}) waiting for id={expected_id}; "
                    f"stderr={self.stderr_tail()!r}"
                )
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped.decode("utf-8"))
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"{self.label}: invalid JSON on stdout: {exc}; line={stripped[:200]!r}"
                ) from exc
            if isinstance(msg, dict) and msg.get("id") == expected_id:
                return msg, len(stripped)
            # Ignore unsolicited notifications (no id or different notification).

    def request(self, method: str, params: dict[str, Any] | None = None, timeout_s: float = 30.0) -> tuple[dict[str, Any], int, int, float]:
        req_id = self._next_id
        self._next_id += 1
        req: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            req["params"] = params
        t0 = time.perf_counter()
        req_bytes = self._send_raw(req)
        resp, resp_bytes = self._recv_for_id(req_id, timeout_s)
        ms = (time.perf_counter() - t0) * 1000.0
        if "error" in resp and resp["error"] is not None:
            raise RuntimeError(f"{self.label}: JSON-RPC error for {method}: {resp['error']}")
        return resp, req_bytes, resp_bytes, ms

    def notify(self, method: str, params: dict[str, Any] | None = None) -> int:
        note: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            note["params"] = params
        return self._send_raw(note)

    def initialize(self, timeout_s: float = 30.0) -> tuple[dict[str, Any], float]:
        resp, _req_b, _resp_b, ms = self.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "bcu-compare-bench", "version": "1.0.0"},
            },
            timeout_s=timeout_s,
        )
        result = resp.get("result") or {}
        server_info = result.get("serverInfo") or {}
        if server_info.get("name") != EXPECTED_SERVER_NAME:
            raise RuntimeError(
                f"{self.label}: serverInfo.name={server_info.get('name')!r}, expected {EXPECTED_SERVER_NAME!r}"
            )
        self.notify("notifications/initialized")
        return result, ms

    def list_tools(self, timeout_s: float = 30.0) -> tuple[list[dict[str, Any]], int, float]:
        resp, _req_b, resp_b, ms = self.request("tools/list", {}, timeout_s=timeout_s)
        tools = (resp.get("result") or {}).get("tools")
        if not isinstance(tools, list):
            raise RuntimeError(f"{self.label}: tools/list did not return a list: {resp!r}")
        return tools, resp_b, ms

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        timeout_s: float = 30.0,
    ) -> ToolCallResult:
        resp, req_b, resp_b, ms = self.request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout_s=timeout_s,
        )
        result = resp.get("result") or {}
        is_error = bool(result.get("isError", False))
        content = result.get("content") or []
        text_raw = ""
        image_b64 = ""
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and not text_raw:
                text_raw = str(block.get("text") or "")
            elif btype == "image" and not image_b64:
                image_b64 = str(block.get("data") or "")
        payload: dict[str, Any] = {}
        if text_raw:
            try:
                parsed = json.loads(text_raw)
                if isinstance(parsed, dict):
                    payload = parsed
                else:
                    payload = {"_raw": parsed}
            except json.JSONDecodeError:
                payload = {"_text": text_raw}
        img_png_bytes = 0
        img_png_valid = False
        if image_b64:
            try:
                raw_png = base64.b64decode(image_b64, validate=False)
                img_png_bytes = len(raw_png)
                img_png_valid = raw_png.startswith(PNG_MAGIC)
            except Exception:
                img_png_bytes = 0
                img_png_valid = False
        return ToolCallResult(
            elapsed_ms=ms,
            is_error=is_error,
            payload=payload,
            text_raw=text_raw,
            text_bytes=len(text_raw.encode("utf-8")),
            req_wire_bytes=req_b,
            resp_wire_bytes=resp_b,
            image_b64_bytes=len(image_b64.encode("ascii", errors="ignore")),
            image_png_bytes=img_png_bytes,
            image_png_valid=img_png_valid,
            raw_rpc=resp,
        )

    def memory_info(self) -> dict[str, Any]:
        return get_process_tree_memory(self.pid)

    def close(self, timeout_s: float = 10.0) -> dict[str, Any]:
        t0 = time.perf_counter()
        exit_code: int | None = None
        forced = False
        if self.proc is not None:
            try:
                if self.proc.stdin is not None and not self.proc.stdin.closed:
                    self.proc.stdin.close()
            except Exception:
                pass
            try:
                exit_code = self.proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                forced = True
                self.proc.terminate()
                try:
                    exit_code = self.proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    exit_code = self.proc.wait(timeout=5.0)
            for stream in (self.proc.stdout, self.proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
        if self._job is not None:
            close_job(self._job)
            self._job = None
        return {
            "shutdown_ms": round((time.perf_counter() - t0) * 1000.0, 4),
            "exit_code": exit_code,
            "forced_kill": forced,
            "stderr_tail": self.stderr_tail(400),
        }


def make_server_env() -> dict[str, str]:
    env = dict(os.environ)
    # Ensure Python imports repo src/ cleanly regardless of editable install state.
    existing = env.get("PYTHONPATH", "")
    parts = [str(SRC)] + ([existing] if existing else [])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    # Remove any accidental empty allowlist override so standard-user fixture is visible.
    if env.get("BCU_ALLOW_PROCESSES") == "":
        env.pop("BCU_ALLOW_PROCESSES", None)
    return env


# ---------------------------------------------------------------------------
# Section 1: Cold-Start + MCP Handshake Latency
# ---------------------------------------------------------------------------


def _one_cold_start(label: str, cmd: list[str], env: dict[str, str], fixture_title: str | None) -> Sample:
    client = McpStdioClient(label, cmd, env=env)
    t_total_0 = time.perf_counter()
    try:
        client.start()
        t_init_0 = time.perf_counter()
        init_res, _ = client.initialize(timeout_s=30.0)
        spawn_to_init_ms = (time.perf_counter() - t_total_0) * 1000.0
        _ = t_init_0

        tools, _tl_bytes, tools_list_ms = client.list_tools(timeout_s=30.0)
        targets_res = client.call_tool("targets", {}, timeout_s=30.0)
        targets_ms = targets_res.elapsed_ms

        shutdown = client.close(timeout_s=10.0)
        total_ms = (time.perf_counter() - t_total_0) * 1000.0

        problems: list[str] = []
        if len(tools) < 3:
            problems.append(f"expected >=3 tools, got {len(tools)}")
        if targets_res.is_error or not targets_res.payload.get("ok"):
            problems.append(f"targets failed: isError={targets_res.is_error} payload={targets_res.payload!r}")
        windows = targets_res.payload.get("windows")
        if not isinstance(windows, list):
            problems.append("targets payload missing windows list")
        elif fixture_title and not any(w.get("title") == fixture_title for w in windows):
            problems.append(f"fixture window {fixture_title!r} not found in targets")
        if shutdown["forced_kill"]:
            problems.append("server required forced kill on shutdown")
        if shutdown["exit_code"] not in (0, None):
            problems.append(f"non-zero exit code {shutdown['exit_code']}")

        tool_names = [str(t.get("name")) for t in tools if isinstance(t, dict)]
        return Sample(
            ms=total_ms,
            ok=not problems,
            error="; ".join(problems) or None,
            detail=f"server_version={(init_res.get('serverInfo') or {}).get('version')!r} tools={len(tool_names)}",
            meta={
                "spawn_to_init_ms": round(spawn_to_init_ms, 4),
                "tools_list_ms": round(tools_list_ms, 4),
                "targets_ms": round(targets_ms, 4),
                "shutdown_ms": shutdown["shutdown_ms"],
                "tool_count": len(tool_names),
                "tool_names": tool_names,
                "windows_count": len(windows) if isinstance(windows, list) else 0,
            },
        )
    except Exception as exc:
        try:
            client.close(timeout_s=3.0)
        except Exception:
            pass
        return Sample(ok=False, error=f"{type(exc).__name__}: {exc}")


def run_cold_start_section(
    blood_cmd: list[str],
    python_cmd: list[str],
    env: dict[str, str],
    samples: int,
    fixture_title: str,
) -> dict[str, Any]:
    print(f"\n=== Section 1: Cold-Start + MCP Handshake ({samples} samples each, alternating) ===", flush=True)
    blood_samples: list[Sample] = []
    python_samples: list[Sample] = []

    for i in range(samples):
        # Alternate who goes first every round to cancel out OS page-cache/thermal drift.
        order = [("blood", blood_cmd, blood_samples), ("python", python_cmd, python_samples)]
        if i % 2 == 1:
            order.reverse()
        for name, cmd, bucket in order:
            s = _one_cold_start(name, cmd, env, fixture_title)
            bucket.append(s)
            ms_str = f"{s.ms:.2f} ms" if s.ms is not None else "ERR"
            state = "ok" if s.ok else f"FAIL: {s.error}"
            print(f"  [cold {i + 1}/{samples}] {name:6s}: {ms_str} ({state})", flush=True)

    b_sum = summarize_samples(blood_samples)
    p_sum = summarize_samples(python_samples)

    def _phase_medians(items: list[Sample]) -> dict[str, float]:
        ok_items = [s for s in items if s.ok and s.meta]
        if not ok_items:
            return {}
        out: dict[str, float] = {}
        for key in ("spawn_to_init_ms", "tools_list_ms", "targets_ms", "shutdown_ms"):
            vals = [float(s.meta[key]) for s in ok_items if key in s.meta]
            if vals:
                out[key] = round(statistics.median(vals), 4)
        return out

    b_sum["phase_medians_ms"] = _phase_medians(blood_samples)
    p_sum["phase_medians_ms"] = _phase_medians(python_samples)
    for bucket, summary in ((blood_samples, b_sum), (python_samples, p_sum)):
        first_ok = next((s for s in bucket if s.ok and s.meta), None)
        if first_ok:
            summary["tool_names"] = first_ok.meta.get("tool_names", [])

    return {
        "samples_per_impl": samples,
        "order": "alternating starting side each round (B/P, P/B, ...)",
        "measures": "Process spawn -> MCP initialize -> notifications/initialized -> tools/list -> targets -> clean EOF shutdown",
        "blood": b_sum,
        "python": p_sum,
        "speedup_median_x": speedup_ratio(p_sum.get("median_ms"), b_sum.get("median_ms")),
        "speedup_p95_x": speedup_ratio(p_sum.get("p95_ms"), b_sum.get("p95_ms")),
        "reduction_pct": pct_reduction(p_sum.get("median_ms"), b_sum.get("median_ms")),
    }


# ---------------------------------------------------------------------------
# Section 2: Raw Windows Backend Latency (exact same live HWND)
# ---------------------------------------------------------------------------

BACKEND_METRIC_NAMES = (
    "uia_cached_read",
    "window_capture",
    "png_encode",
    "invoke_to_observed_saved",
    "value_set_to_readback",
    "noop_invoke",
)


@dataclass
class _PyBackendBench:
    engine: Any
    capture_mod: Any
    win32_mod: Any
    hwnd: int
    controls: dict[str, int]
    poll_timeout: float
    run_id: str
    save_rid: tuple[int, ...] = ()
    noop_rid: tuple[int, ...] = ()
    reset_rid: tuple[int, ...] = ()
    status_rid: tuple[int, ...] = ()
    edit_rid: tuple[int, ...] = ()
    expected_size: tuple[int, int] = (0, 0)
    cached_image: Any = None


def _py_node_by_rid(read: Any, rid: tuple[int, ...]) -> Any | None:
    for node in read.nodes:
        if node.runtime_id == rid:
            return node
    return None


def _py_outcome_ok(outcome: Any, via: str) -> bool:
    return (
        outcome.sent is True
        and outcome.via == via
        and outcome.error is None
        and outcome.uncertain is False
    )


def _py_prepare_status(b: _PyBackendBench, target: str) -> None:
    status_hwnd = b.controls["status_label"]
    if control_text(status_hwnd) != target:
        outcome = b.engine.dispatch(b.hwnd, b.reset_rid, "press")
        if not _py_outcome_ok(outcome, "InvokePattern"):
            raise RuntimeError(f"Reset dispatch failed: {outcome}")
    deadline = time.perf_counter() + b.poll_timeout
    while control_text(status_hwnd) != target:
        if time.perf_counter() >= deadline:
            raise RuntimeError(f"status did not reach {target!r}")
        time.sleep(0.002)
    read = b.engine.read_window(b.hwnd)
    node = _py_node_by_rid(read, b.status_rid)
    if node is None or node.name != target:
        raise RuntimeError(f"UIA status after reset is {getattr(node, 'name', None)!r}, expected {target!r}")


def _py_discover(b: _PyBackendBench) -> None:
    read = b.engine.read_window(b.hwnd)
    if read.error or not read.nodes:
        raise RuntimeError(f"Python UIA baseline read failed: error={read.error!r} nodes={len(read.nodes)}")
    nodes = list(read.nodes)

    def one(pred: Callable[[Any], bool], desc: str) -> Any:
        hits = [n for n in nodes if pred(n)]
        if len(hits) != 1:
            raise RuntimeError(f"expected 1 {desc}, found {len(hits)}")
        return hits[0]

    save = one(lambda n: n.name == "Save" and "invoke" in n.patterns, "Save button")
    noop = one(lambda n: n.name == "Do nothing" and "invoke" in n.patterns, "Do nothing button")
    reset = one(lambda n: n.name == "Reset" and "invoke" in n.patterns, "Reset button")
    status_text = control_text(b.controls["status_label"])
    status = one(lambda n: n.role == "Text" and n.name == status_text, f"status text {status_text!r}")
    edit_text = control_text(b.controls["name_edit"])
    edits = [n for n in nodes if n.role == "Edit" and "value" in n.patterns and not n.password and n.value_readonly is False]
    preferred = [n for n in edits if (n.value or "") == edit_text] or [n for n in edits if n.name == "Name"]
    if len(preferred) != 1:
        preferred = sorted(edits, key=lambda n: n.rect.y)[:1]
    if len(preferred) != 1:
        raise RuntimeError(f"could not uniquely identify name_edit among {len(edits)} edits")
    edit = preferred[0]
    info = b.win32_mod.get_window_info(b.hwnd)
    if info is None:
        raise RuntimeError("win32.get_window_info returned None")
    b.save_rid = save.runtime_id
    b.noop_rid = noop.runtime_id
    b.reset_rid = reset.runtime_id
    b.status_rid = status.runtime_id
    b.edit_rid = edit.runtime_id
    b.expected_size = (info.rect.w, info.rect.h)
    img, _method = b.capture_mod.capture_window(b.hwnd)
    b.cached_image = img


def _py_metric_uia_read(b: _PyBackendBench, idx: int) -> Sample:
    t0 = time.perf_counter()
    read = b.engine.read_window(b.hwnd)
    ms = (time.perf_counter() - t0) * 1000.0
    problems: list[str] = []
    if read.error:
        problems.append(f"error={read.error!r}")
    if not read.complete:
        problems.append("complete=False")
    if read.unreadable:
        problems.append(f"unreadable={read.unreadable}")
    direct_status = control_text(b.controls["status_label"])
    sn = _py_node_by_rid(read, b.status_rid)
    if sn is None or sn.name != direct_status:
        problems.append(f"status mismatch uia={getattr(sn, 'name', None)!r} win32={direct_status!r}")
    direct_name = control_text(b.controls["name_edit"])
    en = _py_node_by_rid(read, b.edit_rid)
    if en is None or (en.value or "") != direct_name:
        problems.append(f"edit mismatch uia={getattr(en, 'value', None)!r} win32={direct_name!r}")
    return Sample(
        ms=ms,
        ok=not problems,
        error="; ".join(problems) or None,
        detail=f"nodes={len(read.nodes)} scanned={read.scanned} complete={read.complete}",
    )


def _py_metric_capture(b: _PyBackendBench, idx: int) -> Sample:
    t0 = time.perf_counter()
    img, method = b.capture_mod.capture_window(b.hwnd)
    ms = (time.perf_counter() - t0) * 1000.0
    b.cached_image = img
    problems: list[str] = []
    if img.size != b.expected_size:
        problems.append(f"size {img.size} != {b.expected_size}")
    lo, hi = img.convert("L").getextrema()
    if lo == hi:
        problems.append("uniform blank image")
    if method not in ("PrintWindow", "PrintWindow(2)"):
        problems.append(f"unexpected method {method!r}")
    return Sample(
        ms=ms,
        ok=not problems,
        error="; ".join(problems) or None,
        detail=f"size={img.width}x{img.height} method={method}",
    )


def _py_metric_png_encode(b: _PyBackendBench, idx: int) -> Sample:
    img = b.cached_image
    if img is None:
        img, _ = b.capture_mod.capture_window(b.hwnd)
        b.cached_image = img
    t0 = time.perf_counter()
    png = b.capture_mod.encode_png(img)
    ms = (time.perf_counter() - t0) * 1000.0
    problems: list[str] = []
    if not png.startswith(PNG_MAGIC):
        problems.append("invalid PNG magic")
    if len(png) < 100:
        problems.append(f"suspiciously small PNG ({len(png)} bytes)")
    return Sample(
        ms=ms,
        ok=not problems,
        error="; ".join(problems) or None,
        detail=f"png_bytes={len(png)} size={img.width}x{img.height}",
        meta={"png_bytes": len(png)},
    )


def _py_metric_invoke_saved(b: _PyBackendBench, idx: int) -> Sample:
    _py_prepare_status(b, "Ready")
    t0 = time.perf_counter()
    outcome = b.engine.dispatch(b.hwnd, b.save_rid, "press")
    observed: float | None = None
    deadline = time.perf_counter() + b.poll_timeout
    while True:
        read = b.engine.read_window(b.hwnd)
        node = _py_node_by_rid(read, b.status_rid)
        if node is not None and node.name == "Saved":
            observed = time.perf_counter()
            break
        if time.perf_counter() >= deadline:
            break
    if observed is None:
        return Sample(ok=False, error=f"Saved not observed within {b.poll_timeout}s")
    ms = (observed - t0) * 1000.0
    problems: list[str] = []
    if not _py_outcome_ok(outcome, "InvokePattern"):
        problems.append(f"bad outcome {outcome}")
    if control_text(b.controls["status_label"]) != "Saved":
        problems.append("Win32 status != Saved")
    return Sample(ms=ms, ok=not problems, error="; ".join(problems) or None, detail="via=InvokePattern win32=Saved")


def _py_metric_value_set(b: _PyBackendBench, idx: int) -> Sample:
    payload = f"bench-py-{b.run_id}-#{idx:02d}"
    t0 = time.perf_counter()
    outcome = b.engine.dispatch(b.hwnd, b.edit_rid, "set", text=payload)
    observed: float | None = None
    deadline = time.perf_counter() + b.poll_timeout
    while True:
        read = b.engine.read_window(b.hwnd)
        node = _py_node_by_rid(read, b.edit_rid)
        if node is not None and node.value == payload:
            observed = time.perf_counter()
            break
        if time.perf_counter() >= deadline:
            break
    if observed is None:
        return Sample(ok=False, error=f"value readback {payload!r} not observed within {b.poll_timeout}s")
    ms = (observed - t0) * 1000.0
    problems: list[str] = []
    if not _py_outcome_ok(outcome, "ValuePattern"):
        problems.append(f"bad outcome {outcome}")
    if control_text(b.controls["name_edit"]) != payload:
        problems.append("Win32 edit text mismatch")
    return Sample(ms=ms, ok=not problems, error="; ".join(problems) or None, detail="via=ValuePattern win32=match")


def _py_metric_noop(b: _PyBackendBench, idx: int) -> Sample:
    _py_prepare_status(b, "Ready")
    status_before = control_text(b.controls["status_label"])
    edit_before = control_text(b.controls["name_edit"])
    t0 = time.perf_counter()
    outcome = b.engine.dispatch(b.hwnd, b.noop_rid, "press")
    ms = (time.perf_counter() - t0) * 1000.0
    problems: list[str] = []
    if not _py_outcome_ok(outcome, "InvokePattern"):
        problems.append(f"bad outcome {outcome}")
    if control_text(b.controls["status_label"]) != status_before:
        problems.append("status changed on noop")
    if control_text(b.controls["name_edit"]) != edit_before:
        problems.append("edit changed on noop")
    return Sample(ms=ms, ok=not problems, error="; ".join(problems) or None, detail="via=InvokePattern unchanged=True")


_PY_BACKEND_FNS: tuple[tuple[str, Callable[[_PyBackendBench, int], Sample]], ...] = (
    ("uia_cached_read", _py_metric_uia_read),
    ("window_capture", _py_metric_capture),
    ("png_encode", _py_metric_png_encode),
    ("invoke_to_observed_saved", _py_metric_invoke_saved),
    ("value_set_to_readback", _py_metric_value_set),
    ("noop_invoke", _py_metric_noop),
)


def _normalize_blood_backend_metric(raw_entry: Any, expected_samples: int) -> dict[str, Any]:
    """Resiliently parse a single metric entry from `bcu.exe --bench-backend` JSON."""
    if not isinstance(raw_entry, dict):
        return {"attempted": 0, "ok": 0, "errors": expected_samples, "error_messages": [f"unexpected entry: {raw_entry!r}"]}

    raw_runs = (
        raw_entry.get("per_run_ms")
        or raw_entry.get("per_run")
        or raw_entry.get("samples_ms")
        or raw_entry.get("runs_ms")
        or raw_entry.get("values_ms")
    )
    ok_vals: list[float] = []
    per_run_norm: list[dict[str, Any]] = []
    errors = int(raw_entry.get("errors", 0) or 0)

    if isinstance(raw_runs, list):
        err_from_runs = 0
        for idx, item in enumerate(raw_runs):
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                v = float(item)
                ok_vals.append(v)
                per_run_norm.append({"run": idx + 1, "ms": round(v, 4), "ok": True, "error": None})
            elif isinstance(item, dict):
                ms_val = item.get("ms")
                is_ok = bool(item.get("ok", ms_val is not None))
                err = item.get("error")
                if is_ok and isinstance(ms_val, (int, float)):
                    ok_vals.append(float(ms_val))
                else:
                    err_from_runs += 1
                per_run_norm.append(
                    {
                        "run": int(item.get("run", idx + 1)),
                        "ms": None if ms_val is None else round(float(ms_val), 4),
                        "ok": is_ok,
                        "error": err,
                    }
                )
        if errors == 0 and err_from_runs > 0:
            errors = err_from_runs
        attempted = int(raw_entry.get("attempted", len(raw_runs)))
        details = raw_entry.get("details")
        if isinstance(details, str):
            details = [details]
        return summarize_values(
            ok_vals,
            attempted=attempted,
            errors=errors,
            per_run_raw=per_run_norm,
            details=details if isinstance(details, list) else None,
        )

    # Fallback when Blood reports only pre-aggregated stats.
    out: dict[str, Any] = {
        "attempted": int(raw_entry.get("attempted", expected_samples)),
        "ok": int(raw_entry.get("ok", 0)),
        "errors": errors,
    }
    for key in ("median_ms", "p95_ms", "mean_ms", "min_ms", "max_ms"):
        if key in raw_entry and isinstance(raw_entry[key], (int, float)):
            out[key] = round(float(raw_entry[key]), 4)
    return out


def run_raw_backend_section(
    blood_exe: Path,
    hwnd: int,
    controls: dict[str, int],
    samples: int,
    poll_timeout: float,
    run_id: str,
) -> dict[str, Any]:
    print(f"\n=== Section 2: Raw Windows Backend Latency ({samples} rotated rounds + 1 warmup, same HWND={hwnd}) ===", flush=True)
    py_metrics: dict[str, dict[str, Any]] = {}
    blood_metrics: dict[str, dict[str, Any]] = {}
    section: dict[str, Any] = {
        "hwnd": hwnd,
        "samples_per_metric": samples,
        "warmup_per_metric": 1,
        "order": "rotated metric order per round (matching tools/bench_windows.py)",
        "metrics": {},
        "blood_raw_output": None,
        "blood_error": None,
        "python_error": None,
    }

    # --- Python direct backend ---
    print("  [backend] Running Python direct backend (bettercomputeruse.uia + capture + win32)...", flush=True)
    reset_fixture_status_win32(hwnd, controls)
    py_engine = None
    try:
        import bettercomputeruse.capture as capture_mod
        import bettercomputeruse.uia as uia_mod
        import bettercomputeruse.win32 as win32_mod

        win32_mod.enable_dpi_awareness()
        py_engine = uia_mod.UIAEngine()
        bench = _PyBackendBench(
            engine=py_engine,
            capture_mod=capture_mod,
            win32_mod=win32_mod,
            hwnd=hwnd,
            controls=controls,
            poll_timeout=poll_timeout,
            run_id=run_id,
        )
        _py_discover(bench)
        # Warmup
        for name, fn in _PY_BACKEND_FNS:
            try:
                w = fn(bench, -1)
                print(f"    [py warmup] {name}: {'ok' if w.ok else w.error}", flush=True)
            except Exception as exc:
                print(f"    [py warmup] {name}: EXC {exc}", flush=True)
        reset_fixture_status_win32(hwnd, controls)

        buckets: dict[str, list[Sample]] = {name: [] for name, _ in _PY_BACKEND_FNS}
        n_metrics = len(_PY_BACKEND_FNS)
        for r in range(samples):
            k = r % n_metrics
            rotated = list(_PY_BACKEND_FNS[k:]) + list(_PY_BACKEND_FNS[:k])
            for name, fn in rotated:
                try:
                    s = fn(bench, r)
                except Exception as exc:
                    s = Sample(ok=False, error=f"{type(exc).__name__}: {exc}")
                buckets[name].append(s)
                ms_txt = f"{s.ms:.2f} ms" if s.ms is not None else "ERR"
                print(f"    [py {r + 1}/{samples}] {name:26s}: {ms_txt} ({'ok' if s.ok else s.error})", flush=True)
        for name in BACKEND_METRIC_NAMES:
            py_metrics[name] = summarize_samples(buckets[name])
    except Exception as exc:
        section["python_error"] = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    finally:
        if py_engine is not None:
            try:
                py_engine.close()
            except Exception:
                pass

    # --- Blood direct backend via --bench-backend ---
    print(f"  [backend] Running Blood direct backend ({blood_exe.name} --bench-backend {hwnd} {samples} {run_id})...", flush=True)
    reset_fixture_status_win32(hwnd, controls)
    t_blood_0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(blood_exe), "--bench-backend", str(hwnd), str(samples), run_id],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(120.0, samples * 20.0),
            check=False,
        )
        section["blood_subprocess_wall_ms"] = round((time.perf_counter() - t_blood_0) * 1000.0, 4)
        section["blood_exit_code"] = proc.returncode
        if proc.stderr.strip():
            section["blood_stderr_tail"] = proc.stderr.strip()[-1000:]
        stdout_text = proc.stdout.strip()
        # Extract JSON object even if diagnostic text appeared before it (defensive).
        first_brace = stdout_text.find("{")
        if first_brace == -1:
            raise RuntimeError(f"--bench-backend produced no JSON (exit={proc.returncode}): {stdout_text[:400]!r}")
        parsed = json.loads(stdout_text[first_brace:])
        section["blood_raw_output"] = parsed
        metrics_container = parsed.get("metrics") if isinstance(parsed.get("metrics"), dict) else parsed
        for name in BACKEND_METRIC_NAMES:
            entry = metrics_container.get(name) if isinstance(metrics_container, dict) else None
            blood_metrics[name] = _normalize_blood_backend_metric(entry, samples)
            med = blood_metrics[name].get("median_ms")
            ok_n = blood_metrics[name].get("ok")
            print(f"    [blood] {name:26s}: median={med} ms (ok={ok_n}/{samples})", flush=True)
    except Exception as exc:
        section["blood_error"] = f"{type(exc).__name__}: {exc}"
        print(f"  [backend] Blood --bench-backend FAILED: {section['blood_error']}", flush=True)

    for name in BACKEND_METRIC_NAMES:
        pm = py_metrics.get(name, {"attempted": 0, "ok": 0, "errors": samples})
        bm = blood_metrics.get(name, {"attempted": 0, "ok": 0, "errors": samples})
        section["metrics"][name] = {
            "blood": bm,
            "python": pm,
            "speedup_median_x": speedup_ratio(pm.get("median_ms"), bm.get("median_ms")),
            "speedup_p95_x": speedup_ratio(pm.get("p95_ms"), bm.get("p95_ms")),
            "reduction_pct": pct_reduction(pm.get("median_ms"), bm.get("median_ms")),
        }

    return section


# ---------------------------------------------------------------------------
# Section 3 & Section 6: End-to-End MCP Tool Latency + Payload/Token Efficiency
# ---------------------------------------------------------------------------


def _find_fixture_target(client: McpStdioClient, fixture_title: str) -> str:
    res = client.call_tool("targets", {})
    if res.is_error or not res.payload.get("ok"):
        raise RuntimeError(f"{client.label}: targets failed: {res.payload!r}")
    windows = res.payload.get("windows") or []
    matches = [w for w in windows if w.get("title") == fixture_title]
    if len(matches) != 1:
        raise RuntimeError(f"{client.label}: expected 1 window titled {fixture_title!r}, found {len(matches)}")
    return str(matches[0]["target"])


def _extract_fixture_refs(payload: dict[str, Any], controls: dict[str, int]) -> dict[str, str]:
    nodes = payload.get("nodes") or []
    refs: dict[str, str] = {}
    edit_candidates: list[dict[str, Any]] = []
    current_edit_text = control_text(controls["name_edit"])

    for n in nodes:
        if not isinstance(n, dict):
            continue
        ref = n.get("ref")
        if not isinstance(ref, str):
            continue
        name = str(n.get("name") or "")
        role = str(n.get("role") or "")
        actions = set(n.get("actions") or [])
        if name == "Save" and "invoke" in actions:
            refs["save"] = ref
        elif name == "Reset" and "invoke" in actions:
            refs["reset"] = ref
        elif name == "Do nothing" and "invoke" in actions:
            refs["noop"] = ref
        elif name == "Enable feature" and ({"toggle", "invoke"} & actions):
            refs["check"] = ref
        elif role == "Edit" and "set" in actions and not n.get("password"):
            edit_candidates.append(n)

    # Identify Name edit (not Notes edit): match current text first, else topmost Edit by y coord.
    exact = [n for n in edit_candidates if str(n.get("value") or "") == current_edit_text]
    if len(exact) == 1:
        refs["edit"] = str(exact[0]["ref"])
    elif edit_candidates:
        def _rect_y(node: dict[str, Any]) -> int:
            r = node.get("rect")
            if isinstance(r, list) and len(r) >= 2:
                return int(r[1])
            return 999999

        edit_candidates.sort(key=_rect_y)
        refs["edit"] = str(edit_candidates[0]["ref"])

    for required in ("save", "edit", "check"):
        if required not in refs:
            raise RuntimeError(f"missing required fixture ref {required!r}; found={refs!r}")
    return refs


def run_mcp_tools_section(
    blood_cmd: list[str],
    python_cmd: list[str],
    env: dict[str, str],
    hwnd: int,
    controls: dict[str, int],
    fixture_title: str,
    samples: int,
    run_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run Section 3 (E2E MCP tool latency) and collect Section 6 (token/payload stats)."""
    print(f"\n=== Section 3: End-to-End MCP Tool Latency ({samples} samples each, live stdio JSON-RPC) ===", flush=True)
    blood = McpStdioClient("blood", blood_cmd, env=env)
    py = McpStdioClient("python", python_cmd, env=env)

    mcp_section: dict[str, Any] = {
        "samples_per_tool": samples,
        "warmup_per_tool": 1,
        "shared_tools": {},
        "workflow_3step": {},
        "blood_smart_look": {},
        "errors": [],
    }
    payload_records: dict[str, list[dict[str, int]]] = {
        "python_look_full": [],
        "blood_look_full": [],
        "blood_look_filter": [],
        "blood_look_diff_unchanged": [],
        "blood_look_diff_changed": [],
        "blood_look_som": [],
        "python_workflow_3step": [],
        "blood_batch_3step": [],
    }

    try:
        blood.start()
        blood.initialize()
        b_target = _find_fixture_target(blood, fixture_title)

        py.start()
        py.initialize()
        p_target = _find_fixture_target(py, fixture_title)

        clients = {"blood": (blood, b_target), "python": (py, p_target)}

        def _record_payload(key: str, text_b: int, req_b: int, resp_b: int, img_png_b: int = 0, round_trips: int = 1) -> None:
            payload_records[key].append(
                {
                    "text_bytes": text_b,
                    "req_wire_bytes": req_b,
                    "resp_wire_bytes": resp_b,
                    "total_wire_bytes": req_b + resp_b,
                    "image_png_bytes": img_png_b,
                    "round_trips": round_trips,
                }
            )

        # ---- 3a. targets ----
        def _run_targets(impl: str, idx: int) -> Sample:
            c, _t = clients[impl]
            res = c.call_tool("targets", {})
            ok = (
                not res.is_error
                and bool(res.payload.get("ok"))
                and any(w.get("title") == fixture_title for w in (res.payload.get("windows") or []))
            )
            return Sample(
                ms=res.elapsed_ms,
                ok=ok,
                error=None if ok else f"targets failed: isError={res.is_error}",
                meta={"text_bytes": res.text_bytes},
            )

        # ---- 3b. look(image="never") ----
        def _run_look_never(impl: str, idx: int) -> Sample:
            c, t = clients[impl]
            res = c.call_tool("look", {"target": t, "image": "never"})
            nodes = res.payload.get("nodes") or []
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"isError={res.is_error} ok={res.payload.get('ok')}")
            if len(nodes) < 6:
                problems.append(f"too few nodes ({len(nodes)})")
            if "fixture-secret-123" in res.text_raw:
                problems.append("SECURITY: password secret leaked in look payload")
            if res.image_png_bytes > 0:
                problems.append("unexpected image returned for image='never'")
            if not problems and idx >= 0:
                _record_payload(f"{impl}_look_full", res.text_bytes, res.req_wire_bytes, res.resp_wire_bytes)
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"nodes={len(nodes)} text_bytes={res.text_bytes}",
                meta={"text_bytes": res.text_bytes, "nodes": len(nodes)},
            )

        # ---- 3c. look(image="always") ----
        def _run_look_always(impl: str, idx: int) -> Sample:
            c, t = clients[impl]
            res = c.call_tool("look", {"target": t, "image": "always"})
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"isError={res.is_error} ok={res.payload.get('ok')}")
            if not res.image_png_valid or res.image_png_bytes < 100:
                problems.append(f"invalid PNG image (bytes={res.image_png_bytes}, valid={res.image_png_valid})")
            if "fixture-secret-123" in res.text_raw:
                problems.append("SECURITY: password secret leaked in look(always)")
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"png_bytes={res.image_png_bytes} b64_bytes={res.image_b64_bytes} text_bytes={res.text_bytes}",
                meta={"text_bytes": res.text_bytes, "image_png_bytes": res.image_png_bytes},
            )

        # ---- 3d. act(action="set") ----
        def _run_act_set(impl: str, idx: int) -> Sample:
            c, t = clients[impl]
            lk = c.call_tool("look", {"target": t, "image": "never"})
            refs = _extract_fixture_refs(lk.payload, controls)
            val = f"mcp-{impl}-{run_id}-{idx:02d}"
            res = c.call_tool("act", {"target": t, "action": "set", "ref": refs["edit"], "text": val})
            direct = control_text(controls["name_edit"])
            verdict = res.payload.get("verdict")
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"isError={res.is_error} payload={res.payload!r}")
            if verdict != "confirmed":
                problems.append(f"verdict={verdict!r} expected 'confirmed'")
            if direct != val:
                problems.append(f"WM_GETTEXT={direct!r} != {val!r}")
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"verdict={verdict} probes={res.payload.get('probes')} elapsed_ms={res.payload.get('elapsed_ms')}",
                meta={"text_bytes": res.text_bytes},
            )

        # ---- 3e. act(action="press" Save) ----
        def _run_act_press(impl: str, idx: int) -> Sample:
            c, t = clients[impl]
            reset_fixture_status_win32(hwnd, controls)
            lk = c.call_tool("look", {"target": t, "image": "never"})
            refs = _extract_fixture_refs(lk.payload, controls)
            res = c.call_tool(
                "act",
                {
                    "target": t,
                    "action": "press",
                    "ref": refs["save"],
                    "expect": {"appears": {"role": "Text", "name": "Saved"}},
                },
            )
            direct = control_text(controls["status_label"])
            verdict = res.payload.get("verdict")
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"isError={res.is_error} payload={res.payload!r}")
            if verdict != "confirmed":
                problems.append(f"verdict={verdict!r} expected 'confirmed'")
            if direct != "Saved":
                problems.append(f"WM_GETTEXT={direct!r} != 'Saved'")
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"verdict={verdict} probes={res.payload.get('probes')} elapsed_ms={res.payload.get('elapsed_ms')}",
                meta={"text_bytes": res.text_bytes},
            )

        shared_specs: list[tuple[str, Callable[[str, int], Sample]]] = [
            ("targets", _run_targets),
            ("look_never", _run_look_never),
            ("look_always", _run_look_always),
            ("act_set", _run_act_set),
            ("act_press_save", _run_act_press),
        ]

        for metric_name, fn in shared_specs:
            print(f"  [mcp] Benchmarking {metric_name}...", flush=True)
            # 1 untimed warmup each
            for impl in ("blood", "python"):
                try:
                    w = fn(impl, -1)
                    if not w.ok:
                        print(f"    [{metric_name} warmup] {impl}: WARN {w.error}", flush=True)
                except Exception as exc:
                    print(f"    [{metric_name} warmup] {impl}: EXC {exc}", flush=True)

            b_runs: list[Sample] = []
            p_runs: list[Sample] = []
            for r in range(samples):
                order = [("blood", b_runs), ("python", p_runs)]
                if r % 2 == 1:
                    order.reverse()
                for impl, bucket in order:
                    try:
                        s = fn(impl, r)
                    except Exception as exc:
                        s = Sample(ok=False, error=f"{type(exc).__name__}: {exc}")
                    bucket.append(s)
            b_sum = summarize_samples(b_runs)
            p_sum = summarize_samples(p_runs)
            mcp_section["shared_tools"][metric_name] = {
                "blood": b_sum,
                "python": p_sum,
                "speedup_median_x": speedup_ratio(p_sum.get("median_ms"), b_sum.get("median_ms")),
                "speedup_p95_x": speedup_ratio(p_sum.get("p95_ms"), b_sum.get("p95_ms")),
                "reduction_pct": pct_reduction(p_sum.get("median_ms"), b_sum.get("median_ms")),
            }
            print(
                f"    {metric_name:16s} | Blood median={b_sum.get('median_ms')} ms ({b_sum['ok']}/{samples}) "
                f"| Python median={p_sum.get('median_ms')} ms ({p_sum['ok']}/{samples}) "
                f"| Speedup={mcp_section['shared_tools'][metric_name]['speedup_median_x']}x",
                flush=True,
            )

        # ---- 3f. 3-step form workflow: Python (3x act) vs Blood (1x batch) ----
        print("  [mcp] Benchmarking 3-step form workflow (Python 3x act vs Blood 1x batch)...", flush=True)

        def _run_py_workflow(idx: int) -> Sample:
            reset_fixture_status_win32(hwnd, controls)
            lk = py.call_tool("look", {"target": p_target, "image": "never"})
            refs = _extract_fixture_refs(lk.payload, controls)
            checked_before = checkbox_checked(controls["enable_check"])
            val = f"wf-py-{run_id}-{idx:02d}"

            t0 = time.perf_counter()
            r1 = py.call_tool("act", {"target": p_target, "action": "set", "ref": refs["edit"], "text": val})
            r2 = py.call_tool("act", {"target": p_target, "action": "press", "ref": refs["check"]})
            r3 = py.call_tool(
                "act",
                {
                    "target": p_target,
                    "action": "press",
                    "ref": refs["save"],
                    "expect": {"appears": {"role": "Text", "name": "Saved"}},
                },
            )
            total_ms = (time.perf_counter() - t0) * 1000.0

            problems: list[str] = []
            for step_i, r in enumerate((r1, r2, r3), 1):
                if r.is_error or not r.payload.get("ok"):
                    problems.append(f"step{step_i} error: {r.payload!r}")
                elif r.payload.get("verdict") not in ("confirmed", "changed"):
                    problems.append(f"step{step_i} verdict={r.payload.get('verdict')!r}")
            if control_text(controls["name_edit"]) != val:
                problems.append("Win32 name_edit mismatch")
            if checkbox_checked(controls["enable_check"]) == checked_before:
                problems.append("Win32 checkbox did not toggle")
            if control_text(controls["status_label"]) != "Saved":
                problems.append("Win32 status != Saved")

            tot_text = r1.text_bytes + r2.text_bytes + r3.text_bytes
            tot_req = r1.req_wire_bytes + r2.req_wire_bytes + r3.req_wire_bytes
            tot_resp = r1.resp_wire_bytes + r2.resp_wire_bytes + r3.resp_wire_bytes
            if not problems and idx >= 0:
                _record_payload("python_workflow_3step", tot_text, tot_req, tot_resp, round_trips=3)
            return Sample(
                ms=total_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"round_trips=3 text_bytes={tot_text} wire_bytes={tot_req + tot_resp}",
                meta={"text_bytes": tot_text, "wire_bytes": tot_req + tot_resp, "round_trips": 3},
            )

        def _run_blood_batch(idx: int) -> Sample:
            reset_fixture_status_win32(hwnd, controls)
            lk = blood.call_tool("look", {"target": b_target, "image": "never"})
            refs = _extract_fixture_refs(lk.payload, controls)
            checked_before = checkbox_checked(controls["enable_check"])
            val = f"wf-blood-{run_id}-{idx:02d}"

            res = blood.call_tool(
                "batch",
                {
                    "target": b_target,
                    "stop_on_fail": True,
                    "compact": True,
                    "steps": [
                        {"action": "set", "ref": refs["edit"], "text": val},
                        {"action": "press", "ref": refs["check"]},
                        {
                            "action": "press",
                            "ref": refs["save"],
                            "expect": {"appears": {"role": "Text", "name": "Saved"}},
                        },
                    ],
                },
            )
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"batch failed: isError={res.is_error} payload={res.payload!r}")
            steps_out = res.payload.get("steps")
            if isinstance(steps_out, list) and len(steps_out) != 3:
                problems.append(f"expected 3 step summaries, got {len(steps_out)}")
            if control_text(controls["name_edit"]) != val:
                problems.append("Win32 name_edit mismatch")
            if checkbox_checked(controls["enable_check"]) == checked_before:
                problems.append("Win32 checkbox did not toggle")
            if control_text(controls["status_label"]) != "Saved":
                problems.append("Win32 status != Saved")

            if not problems and idx >= 0:
                _record_payload(
                    "blood_batch_3step",
                    res.text_bytes,
                    res.req_wire_bytes,
                    res.resp_wire_bytes,
                    round_trips=1,
                )
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"round_trips=1 text_bytes={res.text_bytes} wire_bytes={res.req_wire_bytes + res.resp_wire_bytes}",
                meta={
                    "text_bytes": res.text_bytes,
                    "wire_bytes": res.req_wire_bytes + res.resp_wire_bytes,
                    "round_trips": 1,
                },
            )

        # Warmup
        for w_fn in (_run_blood_batch, _run_py_workflow):
            try:
                w = w_fn(-1)
                if not w.ok:
                    print(f"    [workflow warmup] WARN: {w.error}", flush=True)
            except Exception as exc:
                print(f"    [workflow warmup] EXC: {exc}", flush=True)

        b_wf: list[Sample] = []
        p_wf: list[Sample] = []
        for r in range(samples):
            order_wf = [("blood", _run_blood_batch, b_wf), ("python", _run_py_workflow, p_wf)]
            if r % 2 == 1:
                order_wf.reverse()
            for _name, fn_wf, bucket in order_wf:
                try:
                    s = fn_wf(r)
                except Exception as exc:
                    s = Sample(ok=False, error=f"{type(exc).__name__}: {exc}")
                bucket.append(s)

        b_wf_sum = summarize_samples(b_wf)
        p_wf_sum = summarize_samples(p_wf)
        mcp_section["workflow_3step"] = {
            "description": "3-step form fill (set Name -> toggle Enable feature -> press Save w/ expect)",
            "blood_batch": b_wf_sum,
            "python_3x_act": p_wf_sum,
            "speedup_median_x": speedup_ratio(p_wf_sum.get("median_ms"), b_wf_sum.get("median_ms")),
            "speedup_p95_x": speedup_ratio(p_wf_sum.get("p95_ms"), b_wf_sum.get("p95_ms")),
            "reduction_pct": pct_reduction(p_wf_sum.get("median_ms"), b_wf_sum.get("median_ms")),
            "round_trips": {"blood": 1, "python": 3, "reduction_x": 3.0},
        }
        print(
            f"    workflow_3step   | Blood batch={b_wf_sum.get('median_ms')} ms (1 RT) "
            f"| Python 3x act={p_wf_sum.get('median_ms')} ms (3 RTs) "
            f"| Speedup={mcp_section['workflow_3step']['speedup_median_x']}x",
            flush=True,
        )

        # ---- 3g. Blood-exclusive smart `look` modes ----
        print("  [mcp] Benchmarking Blood-exclusive smart look modes (filter, diff_only, som)...", flush=True)

        def _run_blood_filter(idx: int) -> Sample:
            res = blood.call_tool(
                "look",
                {
                    "target": b_target,
                    "image": "never",
                    "filter": {"role": "Button", "actionable_only": True},
                },
            )
            nodes = res.payload.get("nodes") or []
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"isError={res.is_error} payload={res.payload!r}")
            if not nodes:
                problems.append("filter returned 0 buttons")
            non_buttons = [n.get("role") for n in nodes if isinstance(n, dict) and n.get("role") != "Button"]
            if non_buttons:
                problems.append(f"non-Button roles returned: {non_buttons!r}")
            if not problems and idx >= 0:
                _record_payload("blood_look_filter", res.text_bytes, res.req_wire_bytes, res.resp_wire_bytes)
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"filtered_nodes={len(nodes)} text_bytes={res.text_bytes}",
                meta={"text_bytes": res.text_bytes, "nodes": len(nodes)},
            )

        def _run_blood_diff_unchanged(idx: int) -> Sample:
            # Ensure baseline head snapshot is current.
            blood.call_tool("look", {"target": b_target, "image": "never"})
            res = blood.call_tool("look", {"target": b_target, "image": "never", "diff_only": True})
            delta = res.payload.get("delta")
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"isError={res.is_error} payload={res.payload!r}")
            if not isinstance(delta, dict):
                problems.append("missing delta object in diff_only response")
            else:
                if delta.get("added") or delta.get("removed") or delta.get("changed"):
                    problems.append(f"expected empty delta on unchanged state, got {delta!r}")
            if not problems and idx >= 0:
                _record_payload("blood_look_diff_unchanged", res.text_bytes, res.req_wire_bytes, res.resp_wire_bytes)
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"text_bytes={res.text_bytes}",
                meta={"text_bytes": res.text_bytes},
            )

        def _run_blood_diff_changed(idx: int) -> Sample:
            reset_fixture_status_win32(hwnd, controls)
            blood.call_tool("look", {"target": b_target, "image": "never"})
            trigger_fixture_save_win32(hwnd, controls)
            res = blood.call_tool("look", {"target": b_target, "image": "never", "diff_only": True})
            delta = res.payload.get("delta")
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"isError={res.is_error} payload={res.payload!r}")
            if not isinstance(delta, dict):
                problems.append("missing delta object")
            else:
                changes = (
                    len(delta.get("added") or [])
                    + len(delta.get("removed") or [])
                    + len(delta.get("changed") or [])
                )
                if changes == 0:
                    problems.append("expected non-empty delta after Ready->Saved transition")
            if not problems and idx >= 0:
                _record_payload("blood_look_diff_changed", res.text_bytes, res.req_wire_bytes, res.resp_wire_bytes)
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"text_bytes={res.text_bytes}",
                meta={"text_bytes": res.text_bytes},
            )

        def _run_blood_som(idx: int) -> Sample:
            res = blood.call_tool("look", {"target": b_target, "image": "always", "som": True})
            som_map = res.payload.get("som_map")
            if som_map is None:
                som_map = res.payload.get("marks")
            problems: list[str] = []
            if res.is_error or not res.payload.get("ok"):
                problems.append(f"isError={res.is_error} payload={res.payload!r}")
            if not res.image_png_valid or res.image_png_bytes < 100:
                problems.append(f"invalid SoM PNG (bytes={res.image_png_bytes})")
            if not isinstance(som_map, list) or len(som_map) == 0:
                problems.append("missing or empty som_map")
            if not problems and idx >= 0:
                _record_payload(
                    "blood_look_som",
                    res.text_bytes,
                    res.req_wire_bytes,
                    res.resp_wire_bytes,
                    img_png_b=res.image_png_bytes,
                )
            return Sample(
                ms=res.elapsed_ms,
                ok=not problems,
                error="; ".join(problems) or None,
                detail=f"som_marks={len(som_map) if isinstance(som_map, list) else 0} png_bytes={res.image_png_bytes} text_bytes={res.text_bytes}",
                meta={
                    "text_bytes": res.text_bytes,
                    "image_png_bytes": res.image_png_bytes,
                    "som_marks": len(som_map) if isinstance(som_map, list) else 0,
                },
            )

        smart_specs: list[tuple[str, Callable[[int], Sample]]] = [
            ("look_filter_buttons", _run_blood_filter),
            ("look_diff_only_unchanged", _run_blood_diff_unchanged),
            ("look_diff_only_changed", _run_blood_diff_changed),
            ("look_som_overlay", _run_blood_som),
        ]
        for s_name, s_fn in smart_specs:
            try:
                w = s_fn(-1)
                if not w.ok:
                    print(f"    [{s_name} warmup] WARN: {w.error}", flush=True)
            except Exception as exc:
                print(f"    [{s_name} warmup] EXC: {exc}", flush=True)
            runs: list[Sample] = []
            for r in range(samples):
                try:
                    runs.append(s_fn(r))
                except Exception as exc:
                    runs.append(Sample(ok=False, error=f"{type(exc).__name__}: {exc}"))
            summary = summarize_samples(runs)
            mcp_section["blood_smart_look"][s_name] = summary
            print(
                f"    {s_name:24s} | Blood median={summary.get('median_ms')} ms ({summary['ok']}/{samples})",
                flush=True,
            )

    except Exception as exc:
        mcp_section["errors"].append(f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        blood.close(timeout_s=5.0)
        py.close(timeout_s=5.0)

    # Aggregate Section 6 (Token / Payload Efficiency) from the exact empirical bytes above.
    def _agg_payload(key: str) -> dict[str, Any]:
        rows = payload_records.get(key) or []
        if not rows:
            return {"samples": 0}
        med_text = round(statistics.median(r["text_bytes"] for r in rows), 1)
        med_wire = round(statistics.median(r["total_wire_bytes"] for r in rows), 1)
        med_resp = round(statistics.median(r["resp_wire_bytes"] for r in rows), 1)
        med_png = round(statistics.median(r["image_png_bytes"] for r in rows), 1)
        return {
            "samples": len(rows),
            "median_text_bytes": med_text,
            "est_tokens": est_tokens(med_text),
            "median_resp_wire_bytes": med_resp,
            "median_total_wire_bytes": med_wire,
            "median_image_png_bytes": med_png,
            "round_trips": rows[0]["round_trips"],
        }

    py_look = _agg_payload("python_look_full")
    b_look = _agg_payload("blood_look_full")
    b_filt = _agg_payload("blood_look_filter")
    b_diff0 = _agg_payload("blood_look_diff_unchanged")
    b_diff1 = _agg_payload("blood_look_diff_changed")
    b_som = _agg_payload("blood_look_som")
    py_wf = _agg_payload("python_workflow_3step")
    b_batch = _agg_payload("blood_batch_3step")

    py_look_b = py_look.get("median_text_bytes")
    py_wf_b = py_wf.get("median_text_bytes")

    ergonomics_section: dict[str, Any] = {
        "token_formula": "est_tokens = utf8_json_bytes / 4.0",
        "observations": {
            "python_look_full": py_look,
            "blood_look_full": {
                **b_look,
                "vs_python_full_reduction_pct": pct_reduction(py_look_b, b_look.get("median_text_bytes")),
            },
            "blood_look_filter": {
                **b_filt,
                "vs_python_full_reduction_pct": pct_reduction(py_look_b, b_filt.get("median_text_bytes")),
                "vs_python_full_ratio_x": speedup_ratio(py_look_b, b_filt.get("median_text_bytes")),
            },
            "blood_look_diff_unchanged": {
                **b_diff0,
                "vs_python_full_reduction_pct": pct_reduction(py_look_b, b_diff0.get("median_text_bytes")),
                "vs_python_full_ratio_x": speedup_ratio(py_look_b, b_diff0.get("median_text_bytes")),
            },
            "blood_look_diff_changed": {
                **b_diff1,
                "vs_python_full_reduction_pct": pct_reduction(py_look_b, b_diff1.get("median_text_bytes")),
                "vs_python_full_ratio_x": speedup_ratio(py_look_b, b_diff1.get("median_text_bytes")),
            },
            "blood_look_som": b_som,
        },
        "workflow_3step": {
            "python_3x_act": py_wf,
            "blood_batch_compact": {
                **b_batch,
                "vs_python_text_reduction_pct": pct_reduction(py_wf_b, b_batch.get("median_text_bytes")),
                "vs_python_text_ratio_x": speedup_ratio(py_wf_b, b_batch.get("median_text_bytes")),
                "vs_python_wire_reduction_pct": pct_reduction(
                    py_wf.get("median_total_wire_bytes"), b_batch.get("median_total_wire_bytes")
                ),
                "round_trip_reduction_x": 3.0,
            },
        },
    }
    return mcp_section, ergonomics_section


# ---------------------------------------------------------------------------
# Section 4: RAM / Memory Usage (GetProcessMemoryInfo on fresh server PIDs)
# ---------------------------------------------------------------------------


def _measure_server_ram(
    label: str,
    cmd: list[str],
    env: dict[str, str],
    hwnd: int,
    controls: dict[str, int],
    fixture_title: str,
    ram_ops: int,
    run_id: str,
) -> dict[str, Any]:
    client = McpStdioClient(label, cmd, env=env)
    timeline: list[dict[str, Any]] = []
    try:
        client.start()
        client.initialize()
        target = _find_fixture_target(client, fixture_title)
        idle = client.memory_info()

        peak_ws_bytes = idle["peak_working_set_bytes"]
        peak_priv_bytes = max(idle["private_bytes"], idle["peak_pagefile_bytes"])

        refs: dict[str, str] = {}
        set_counter = 0
        for op_i in range(1, ram_ops + 1):
            # Mix: odd ops are look(image="always"), even ops alternate act(set) and act(press Save).
            if op_i % 2 == 1:
                if op_i > 1 and (op_i % 4 == 1):
                    reset_fixture_status_win32(hwnd, controls)
                res = client.call_tool("look", {"target": target, "image": "always"})
                op_name = "look(always)"
                if not res.is_error and res.payload.get("ok"):
                    refs = _extract_fixture_refs(res.payload, controls)
            elif op_i % 4 == 2:
                set_counter += 1
                res = client.call_tool(
                    "act",
                    {
                        "target": target,
                        "action": "set",
                        "ref": refs["edit"],
                        "text": f"ram-{label}-{run_id}-{set_counter:02d}",
                    },
                )
                op_name = "act(set)"
            else:
                res = client.call_tool(
                    "act",
                    {
                        "target": target,
                        "action": "press",
                        "ref": refs["save"],
                        "expect": {"appears": {"role": "Text", "name": "Saved"}},
                    },
                )
                op_name = "act(press)"

            snap_mem = client.memory_info()
            peak_ws_bytes = max(peak_ws_bytes, snap_mem["working_set_bytes"], snap_mem["peak_working_set_bytes"])
            peak_priv_bytes = max(peak_priv_bytes, snap_mem["private_bytes"], snap_mem["peak_pagefile_bytes"])
            timeline.append(
                {
                    "op": op_i,
                    "call": op_name,
                    "ok": (not res.is_error) and bool(res.payload.get("ok")),
                    "working_set_mb": snap_mem["working_set_mb"],
                    "private_mb": snap_mem["private_mb"],
                    "peak_working_set_mb": snap_mem["peak_working_set_mb"],
                    "peak_pagefile_mb": snap_mem["peak_pagefile_mb"],
                }
            )

        final_mem = client.memory_info()
        peak_ws_bytes = max(peak_ws_bytes, final_mem["working_set_bytes"], final_mem["peak_working_set_bytes"])
        peak_priv_bytes = max(peak_priv_bytes, final_mem["private_bytes"], final_mem["peak_pagefile_bytes"])
        mb = 1024.0 * 1024.0
        return {
            "ok": True,
            "pid": client.pid,
            "ops_executed": len(timeline),
            "ops_ok": sum(1 for t in timeline if t["ok"]),
            "idle": idle,
            "peak": {
                "working_set_bytes": peak_ws_bytes,
                "working_set_mb": round(peak_ws_bytes / mb, 3),
                "private_bytes": peak_priv_bytes,
                "private_mb": round(peak_priv_bytes / mb, 3),
            },
            "final": final_mem,
            "timeline": timeline,
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "timeline": timeline}
    finally:
        client.close(timeout_s=5.0)


def run_memory_section(
    blood_cmd: list[str],
    python_cmd: list[str],
    env: dict[str, str],
    hwnd: int,
    controls: dict[str, int],
    fixture_title: str,
    ram_ops: int,
    run_id: str,
) -> dict[str, Any]:
    print(f"\n=== Section 4: RAM / Memory Usage (GetProcessMemoryInfo, idle + {ram_ops} mixed calls) ===", flush=True)
    reset_fixture_status_win32(hwnd, controls)
    b_mem = _measure_server_ram("blood", blood_cmd, env, hwnd, controls, fixture_title, ram_ops, run_id)
    reset_fixture_status_win32(hwnd, controls)
    p_mem = _measure_server_ram("python", python_cmd, env, hwnd, controls, fixture_title, ram_ops, run_id)

    def _get(d: dict[str, Any], *keys: str) -> float | None:
        cur: Any = d
        for k in keys:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(k)
        return float(cur) if isinstance(cur, (int, float)) else None

    b_idle_ws = _get(b_mem, "idle", "working_set_mb")
    p_idle_ws = _get(p_mem, "idle", "working_set_mb")
    b_idle_priv = _get(b_mem, "idle", "private_mb")
    p_idle_priv = _get(p_mem, "idle", "private_mb")
    b_peak_ws = _get(b_mem, "peak", "working_set_mb")
    p_peak_ws = _get(p_mem, "peak", "working_set_mb")
    b_peak_priv = _get(b_mem, "peak", "private_mb")
    p_peak_priv = _get(p_mem, "peak", "private_mb")

    print(
        f"  [ram] Idle WS:   Blood={b_idle_ws} MB | Python={p_idle_ws} MB | Ratio={speedup_ratio(p_idle_ws, b_idle_ws)}x",
        flush=True,
    )
    print(
        f"  [ram] Idle Priv: Blood={b_idle_priv} MB | Python={p_idle_priv} MB | Ratio={speedup_ratio(p_idle_priv, b_idle_priv)}x",
        flush=True,
    )
    print(
        f"  [ram] Peak WS:   Blood={b_peak_ws} MB | Python={p_peak_ws} MB | Ratio={speedup_ratio(p_peak_ws, b_peak_ws)}x",
        flush=True,
    )
    print(
        f"  [ram] Peak Priv: Blood={b_peak_priv} MB | Python={p_peak_priv} MB | Ratio={speedup_ratio(p_peak_priv, b_peak_priv)}x",
        flush=True,
    )

    return {
        "api": "Win32 GetProcessMemoryInfo (PROCESS_MEMORY_COUNTERS_EX)",
        "workload": f"{ram_ops} mixed calls alternating look(image='always'), act(set), and act(press Save)",
        "blood": b_mem,
        "python": p_mem,
        "ratios": {
            "idle_working_set_x": speedup_ratio(p_idle_ws, b_idle_ws),
            "idle_working_set_reduction_pct": pct_reduction(p_idle_ws, b_idle_ws),
            "idle_private_x": speedup_ratio(p_idle_priv, b_idle_priv),
            "idle_private_reduction_pct": pct_reduction(p_idle_priv, b_idle_priv),
            "peak_working_set_x": speedup_ratio(p_peak_ws, b_peak_ws),
            "peak_working_set_reduction_pct": pct_reduction(p_peak_ws, b_peak_ws),
            "peak_private_x": speedup_ratio(p_peak_priv, b_peak_priv),
            "peak_private_reduction_pct": pct_reduction(p_peak_priv, b_peak_priv),
        },
    }


# ---------------------------------------------------------------------------
# Section 5: Code Size, Disk Footprint & Dependency Count
# ---------------------------------------------------------------------------


def _count_source_files(paths: list[Path], comment_prefix: str) -> dict[str, Any]:
    total_lines = 0
    non_blank_lines = 0
    code_lines = 0
    total_bytes = 0
    per_file: list[dict[str, Any]] = []

    for path in sorted(paths):
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        nb = sum(1 for ln in lines if ln.strip())
        cl = sum(1 for ln in lines if ln.strip() and not ln.strip().startswith(comment_prefix))
        total_lines += len(lines)
        non_blank_lines += nb
        code_lines += cl
        total_bytes += len(raw)
        per_file.append(
            {
                "file": str(path.relative_to(ROOT)).replace("\\", "/"),
                "lines_total": len(lines),
                "lines_non_blank": nb,
                "lines_code": cl,
                "bytes": len(raw),
            }
        )

    return {
        "file_count": len(per_file),
        "lines_total": total_lines,
        "lines_non_blank": non_blank_lines,
        "lines_code": code_lines,
        "bytes": total_bytes,
        "kb": round(total_bytes / 1024.0, 2),
        "files": per_file,
    }


def _dir_size(path: Path) -> tuple[int, int]:
    total_bytes = 0
    file_count = 0
    if not path.exists():
        return 0, 0
    for root_dir, _dirs, files in os.walk(path):
        for fname in files:
            fpath = os.path.join(root_dir, fname)
            try:
                total_bytes += os.path.getsize(fpath)
                file_count += 1
            except OSError:
                pass
    return total_bytes, file_count


def run_code_and_footprint_section(blood_exe: Path) -> dict[str, Any]:
    print("\n=== Section 5: Code Size, Disk Footprint & Dependency Count ===", flush=True)
    blood_all = sorted((ROOT / "src").glob("*.blood")) if (ROOT / "src").is_dir() else []
    blood_prod = [p for p in blood_all if not p.name.endswith("_tests.blood")]
    blood_tests = [p for p in blood_all if p.name.endswith("_tests.blood")]

    py_prod = sorted((LEGACY_PY_ROOT / "src" / "bettercomputeruse").glob("*.py")) if (LEGACY_PY_ROOT / "src" / "bettercomputeruse").is_dir() else []

    blood_prod_stats = _count_source_files(blood_prod, "//")
    blood_all_stats = _count_source_files(blood_all, "//")
    blood_test_stats = _count_source_files(blood_tests, "//")
    py_prod_stats = _count_source_files(py_prod, "#")

    # Binary size
    blood_bin_bytes = blood_exe.stat().st_size if blood_exe.is_file() else 0
    blood_bin_mb = round(blood_bin_bytes / (1024.0 * 1024.0), 3)

    # .venv footprint
    venv_dir = ROOT / ".venv"
    venv_bytes, venv_files = _dir_size(venv_dir)
    venv_mb = round(venv_bytes / (1024.0 * 1024.0), 3)

    # Python dependencies from pyproject.toml + installed dist-info count
    direct_deps: list[str] = []
    optional_ocr_deps: list[str] = []
    pyproject_path = LEGACY_PY_ROOT / "pyproject.toml"
    if pyproject_path.is_file():
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        proj = data.get("project") or {}
        direct_deps = list(proj.get("dependencies") or [])
        optional_ocr_deps = list((proj.get("optional-dependencies") or {}).get("ocr") or [])

    site_packages = venv_dir / "Lib" / "site-packages"
    installed_dists = (
        sorted(p.name for p in site_packages.glob("*.dist-info") if p.is_dir())
        if site_packages.is_dir()
        else []
    )

    print(
        f"  [code] Blood prod: {blood_prod_stats['file_count']} files, "
        f"{blood_prod_stats['lines_non_blank']} non-blank LOC ({blood_prod_stats['kb']} KB) | "
        f"Python prod: {py_prod_stats['file_count']} files, "
        f"{py_prod_stats['lines_non_blank']} non-blank LOC ({py_prod_stats['kb']} KB)",
        flush=True,
    )
    print(
        f"  [disk] Blood bcu.exe: {blood_bin_mb} MB (0 external pkgs) | "
        f"Python .venv: {venv_mb} MB ({venv_files} files, {len(direct_deps)} direct / {len(installed_dists)} installed pkgs)",
        flush=True,
    )

    return {
        "source": {
            "blood_production": blood_prod_stats,
            "blood_tests": blood_test_stats,
            "blood_all": blood_all_stats,
            "python_production": py_prod_stats,
        },
        "distribution": {
            "blood_binary_path": str(blood_exe),
            "blood_binary_bytes": blood_bin_bytes,
            "blood_binary_mb": blood_bin_mb,
            "blood_external_runtime_deps": 0,
            "blood_os_dlls": [
                "user32.dll",
                "gdi32.dll",
                "kernel32.dll",
                "advapi32.dll",
                "dwmapi.dll",
                "ole32.dll",
                "oleaut32.dll",
                "shell32.dll",
            ],
            "python_venv_bytes": venv_bytes,
            "python_venv_mb": venv_mb,
            "python_venv_file_count": venv_files,
            "python_direct_runtime_deps": direct_deps,
            "python_direct_runtime_dep_count": len(direct_deps),
            "python_optional_ocr_deps": optional_ocr_deps,
            "python_installed_dist_count": len(installed_dists),
            "footprint_reduction_x": speedup_ratio(venv_mb, blood_bin_mb),
            "footprint_reduction_pct": pct_reduction(venv_mb, blood_bin_mb),
        },
    }


# ---------------------------------------------------------------------------
# Section 7: Correctness & Mistake Rate Integration (--parity-json)
# ---------------------------------------------------------------------------


def load_parity_report(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"status": "not_provided", "path": None}
    if not path.is_file():
        return {"status": "missing", "path": str(path)}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"status": "parse_error", "path": str(path), "error": f"{type(exc).__name__}: {exc}"}

    # Native schema from tools/test_blood_mcp_parity.py:
    #   shared_parity_results: {blood: [{id, status, mistakes, detail, ...}], python: [...]}
    #   blood_exclusive_results: [{id, status, mistakes, detail, ...}]
    #   summary: {shared_parity: {blood: {...}, python: {...}}, blood_exclusive: {blood: {...}}}
    shared_rows: list[dict[str, Any]] = []
    exclusive_rows: list[dict[str, Any]] = []

    def _case_passed(case: Any) -> bool | None:
        if not isinstance(case, dict):
            return None
        status = str(case.get("status") or "").upper()
        if status == "PASS":
            return True
        if status in ("FAIL", "ERROR"):
            return False
        if "passed" in case:
            return bool(case["passed"])
        if "ok" in case:
            return bool(case["ok"])
        return None

    def _case_err(case: Any) -> str:
        if not isinstance(case, dict):
            return ""
        mistakes = case.get("mistakes")
        if isinstance(mistakes, list) and mistakes:
            return "; ".join(str(m) for m in mistakes[:3])
        return str(case.get("error") or case.get("reason") or "")

    spr = raw.get("shared_parity_results")
    if isinstance(spr, dict) and (isinstance(spr.get("blood"), list) or isinstance(spr.get("python"), list)):
        b_list = spr.get("blood") or []
        p_list = spr.get("python") or []
        b_by_id = {str(c.get("id") or c.get("name")): c for c in b_list if isinstance(c, dict)}
        p_by_id = {str(c.get("id") or c.get("name")): c for c in p_list if isinstance(c, dict)}
        ordered_ids = list(dict.fromkeys(list(p_by_id.keys()) + list(b_by_id.keys())))
        for cid in ordered_ids:
            bc = b_by_id.get(cid)
            pc = p_by_id.get(cid)
            shared_rows.append(
                {
                    "name": cid,
                    "blood_ok": _case_passed(bc),
                    "python_ok": _case_passed(pc),
                    "blood_mistakes": len(bc.get("mistakes") or []) if isinstance(bc, dict) else 0,
                    "python_mistakes": len(pc.get("mistakes") or []) if isinstance(pc, dict) else 0,
                    "blood_error": _case_err(bc),
                    "python_error": _case_err(pc),
                }
            )
        for ec in raw.get("blood_exclusive_results") or []:
            if not isinstance(ec, dict):
                continue
            exclusive_rows.append(
                {
                    "name": str(ec.get("id") or ec.get("name") or "unnamed"),
                    "blood_ok": _case_passed(ec),
                    "blood_mistakes": len(ec.get("mistakes") or []),
                    "blood_error": _case_err(ec),
                }
            )
    else:
        # Generic fallback schema
        raw_shared = (
            raw.get("shared_tests")
            or raw.get("parity_tests")
            or raw.get("shared")
            or raw.get("parity")
            or []
        )
        raw_excl = (
            raw.get("blood_exclusive_tests")
            or raw.get("blood_exclusive")
            or raw.get("exclusive_tests")
            or raw.get("exclusive")
            or raw.get("new_capabilities")
            or []
        )
        if not raw_shared and isinstance(raw.get("tests") or raw.get("results"), list):
            for item in raw.get("tests") or raw.get("results") or []:
                if not isinstance(item, dict):
                    continue
                scope = str(item.get("suite") or item.get("scope") or item.get("category") or "").lower()
                if "exclus" in scope or "blood_only" in scope or item.get("blood_only") is True:
                    raw_excl.append(item)
                else:
                    raw_shared.append(item)

        def _extract_pass(val: Any) -> bool | None:
            if isinstance(val, bool):
                return val
            if isinstance(val, dict):
                return _case_passed(val)
            if isinstance(val, str):
                low = val.lower()
                if low in ("pass", "passed", "ok"):
                    return True
                if low in ("fail", "failed", "error"):
                    return False
            return None

        if isinstance(raw_shared, dict):
            raw_shared = [{"name": k, **v} if isinstance(v, dict) else {"name": k, "result": v} for k, v in raw_shared.items()]
        if isinstance(raw_excl, dict):
            raw_excl = [{"name": k, **v} if isinstance(v, dict) else {"name": k, "result": v} for k, v in raw_excl.items()]

        for item in raw_shared:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("test") or item.get("id") or "unnamed")
            b_ok = _extract_pass(item.get("blood"))
            p_ok = _extract_pass(item.get("python"))
            if b_ok is None and "blood_ok" in item:
                b_ok = bool(item["blood_ok"])
            if p_ok is None and "python_ok" in item:
                p_ok = bool(item["python_ok"])
            shared_rows.append(
                {
                    "name": name,
                    "blood_ok": b_ok,
                    "python_ok": p_ok,
                    "blood_mistakes": 0 if b_ok else 1,
                    "python_mistakes": 0 if p_ok else 1,
                    "blood_error": _case_err(item.get("blood")) or str(item.get("blood_error") or ""),
                    "python_error": _case_err(item.get("python")) or str(item.get("python_error") or ""),
                }
            )

        for item in raw_excl:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("test") or item.get("id") or "unnamed")
            b_ok = _extract_pass(item.get("blood") if "blood" in item else item)
            exclusive_rows.append(
                {
                    "name": name,
                    "blood_ok": b_ok,
                    "blood_mistakes": 0 if b_ok else 1,
                    "blood_error": _case_err(item.get("blood")) or str(item.get("error") or ""),
                }
            )

    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}

    def _tally(rows: list[dict[str, Any]], key: str, m_key: str) -> tuple[int, int, int, int]:
        counted = [r for r in rows if r.get(key) is not None]
        passed = sum(1 for r in counted if r.get(key) is True)
        failed = sum(1 for r in counted if r.get(key) is False)
        mistakes = sum(int(r.get(m_key, 0) or 0) for r in counted)
        return len(counted), passed, failed, mistakes

    s_total_b, s_pass_b, s_fail_b, s_mist_b = _tally(shared_rows, "blood_ok", "blood_mistakes")
    s_total_p, s_pass_p, s_fail_p, s_mist_p = _tally(shared_rows, "python_ok", "python_mistakes")
    e_total_b, e_pass_b, e_fail_b, e_mist_b = _tally(exclusive_rows, "blood_ok", "blood_mistakes")

    sp_sum = summary.get("shared_parity") if isinstance(summary.get("shared_parity"), dict) else {}
    if s_total_b == 0 and isinstance(sp_sum.get("blood"), dict):
        s_pass_b = int(sp_sum["blood"].get("passed", 0))
        s_fail_b = int(sp_sum["blood"].get("failed", 0)) + int(sp_sum["blood"].get("errors", 0))
        s_total_b = int(sp_sum["blood"].get("total", s_pass_b + s_fail_b))
        s_mist_b = int(sp_sum["blood"].get("mistakes", s_fail_b))
    if s_total_p == 0 and isinstance(sp_sum.get("python"), dict):
        s_pass_p = int(sp_sum["python"].get("passed", 0))
        s_fail_p = int(sp_sum["python"].get("failed", 0)) + int(sp_sum["python"].get("errors", 0))
        s_total_p = int(sp_sum["python"].get("total", s_pass_p + s_fail_p))
        s_mist_p = int(sp_sum["python"].get("mistakes", s_fail_p))

    def _rate(fails: int, total: int) -> float | None:
        if total <= 0:
            return None
        return round((fails / total) * 100.0, 2)

    return {
        "status": "loaded",
        "path": str(path),
        "shared_summary": {
            "blood": {
                "total": s_total_b,
                "passed": s_pass_b,
                "failed": s_fail_b,
                "mistakes": s_mist_b,
                "mistake_rate_pct": _rate(s_fail_b, s_total_b),
            },
            "python": {
                "total": s_total_p,
                "passed": s_pass_p,
                "failed": s_fail_p,
                "mistakes": s_mist_p,
                "mistake_rate_pct": _rate(s_fail_p, s_total_p),
            },
        },
        "blood_exclusive_summary": {
            "total": e_total_b,
            "passed": e_pass_b,
            "failed": e_fail_b,
            "mistakes": e_mist_b,
            "mistake_rate_pct": _rate(e_fail_b, e_total_b),
        },
        "shared_tests": shared_rows,
        "blood_exclusive_tests": exclusive_rows,
        "raw_summary": summary,
    }


# ---------------------------------------------------------------------------
# Feature Matrix (static ground-truth comparison of shipped tool surfaces)
# ---------------------------------------------------------------------------

FEATURE_MATRIX: list[dict[str, str]] = [
    {"capability": "MCP Server Tools", "blood": "7 (`targets`, `look`, `act`, `batch`, `clipboard`, `launch`, `shell`)", "python": "3 (`targets`, `look`, `act`)"},
    {"capability": "Runtime Distribution", "blood": "Single native AOT `.exe` (0 external packages)", "python": "Python 3.12+ + `.venv` (5 direct / 40+ transitive pkgs)"},
    {"capability": "Target Filtering (`targets`)", "blood": "`process`, `title_contains`, `include_minimized`", "python": "All visible windows only"},
    {"capability": "Allowlist `BCU_ALLOW_PROCESSES`", "blood": "Unset=all, empty `\"\"`=deny all, path or basename match", "python": "Empty treated same as unset (all); basename only"},
    {"capability": "Smart `look` Filtering", "blood": "`filter={role, name_contains, value_contains, actionable_only, max_nodes}`", "python": "Full node tree only"},
    {"capability": "Delta Observation (`diff_only`)", "blood": "`look(diff_only=true)` returns only `added`/`removed`/`changed`", "python": "Not supported"},
    {"capability": "Set-of-Mark Overlay (`som`)", "blood": "`look(image='always', som=true)` draws numbered boxes + `som_map`", "python": "Not supported"},
    {"capability": "Lazy GDI Capture Optimization", "blood": "Skips `PrintWindow` on `look(never)` & semantic UIA `act`", "python": "Captures bitmap on every `_probe`"},
    {"capability": "Supported `act` Actions", "blood": "10 (`press`, `set`, `click` 1/2/3 + mid, `drag`, `keys`, `type`, `scroll`, `hover`, `wait_for`, `window`)", "python": "6 (`press`, `set`, `click` 1/2 L/R, `drag`, `keys`, `type`)"},
    {"capability": "Multi-Step Atomic Batching", "blood": "`batch` (up to 20 steps, `stop_on_fail`, `compact` delta, 1 round-trip)", "python": "Not supported (N sequential MCP round-trips)"},
    {"capability": "Clipboard / Launch / Shell Tools", "blood": "Built-in bounded `clipboard`, `launch` (auto-registers target), `shell`", "python": "Not supported"},
    {"capability": "Password Redaction & Masking", "blood": "Value omitted + opaque `(72,72,72)` mask + `image_suppressed` on incomplete UIA", "python": "Value omitted + opaque `(72,72,72)` mask + `image_suppressed` on incomplete UIA"},
    {"capability": "Watchdog Loop & Oscillation Guard", "blood": "2-strike block, `ambiguous` poison, `already` non-clearing, A-B-A-B oscillation", "python": "2-strike block, `ambiguous` poison, `already` non-clearing, A-B-A-B oscillation"},
    {"capability": "Pure PNG Encoder", "blood": "Native Blood zlib/DEFLATE + CRC32 + Adler32 (zero PIL/numpy)", "python": "Pillow (`PIL.Image`) + NumPy"},
]


# ---------------------------------------------------------------------------
# Publication-grade Markdown Report Renderer
# ---------------------------------------------------------------------------


def _fmt_ms(val: float | None) -> str:
    return "n/a" if val is None else f"{val:.2f}"


def _fmt_range(summary: dict[str, Any]) -> str:
    lo = summary.get("min_ms")
    hi = summary.get("max_ms")
    if lo is None or hi is None:
        return "n/a"
    return f"{lo:.2f}–{hi:.2f}"


def _fmt_x(val: float | None) -> str:
    if val is None:
        return "n/a"
    return f"**{val:.2f}x**"


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "n/a"
    sign = "-" if val > 0 else "+"
    return f"{sign}{abs(val):.1f}%"


def render_markdown_report(report: dict[str, Any]) -> str:
    host = report["host"]
    cold = report["cold_start"]
    backend = report["raw_backend"]
    mcp = report["mcp_tools"]
    ram = report["memory"]
    code = report["code_and_footprint"]
    erg = report["ergonomics_and_tokens"]
    parity = report["parity"]

    lines: list[str] = []
    add = lines.append

    add("# BetterComputerUse: Blood (`bcu.exe`) vs Python — Head-to-Head Benchmark Report")
    add("")
    add(
        "Empirical A/B comparison of the native Blood AOT implementation (`blood/bcu.exe`) against "
        "the reference Python implementation (`.venv\\Scripts\\python.exe -m bettercomputeruse.server`) "
        "on the exact same Windows host and live native Win32 fixture (`tests/fixtures/win32_window.py`)."
    )
    add("")

    # --- Executive Summary Table ---
    add("## Executive Summary")
    add("")
    add("| Dimension | Blood (`bcu.exe`) | Python (`.venv`) | Advantage (Blood vs Python) |")
    add("| --- | ---: | ---: | ---: |")

    add(
        f"| **Cold-Start + MCP Handshake** (median) | {_fmt_ms(cold['blood'].get('median_ms'))} ms | "
        f"{_fmt_ms(cold['python'].get('median_ms'))} ms | {_fmt_x(cold.get('speedup_median_x'))} faster |"
    )
    b_uia = backend["metrics"]["uia_cached_read"]
    add(
        f"| **Raw Backend: UIA Cached Read** (median) | {_fmt_ms(b_uia['blood'].get('median_ms'))} ms | "
        f"{_fmt_ms(b_uia['python'].get('median_ms'))} ms | {_fmt_x(b_uia.get('speedup_median_x'))} |"
    )
    b_cap = backend["metrics"]["window_capture"]
    add(
        f"| **Raw Backend: Window Capture** (median) | {_fmt_ms(b_cap['blood'].get('median_ms'))} ms | "
        f"{_fmt_ms(b_cap['python'].get('median_ms'))} ms | {_fmt_x(b_cap.get('speedup_median_x'))} |"
    )
    b_png = backend["metrics"]["png_encode"]
    add(
        f"| **Raw Backend: PNG Encode** (median) | {_fmt_ms(b_png['blood'].get('median_ms'))} ms | "
        f"{_fmt_ms(b_png['python'].get('median_ms'))} ms | {_fmt_x(b_png.get('speedup_median_x'))} |"
    )
    m_ln = mcp["shared_tools"].get("look_never", {})
    add(
        f"| **MCP `look(image=\"never\")`** (median) | {_fmt_ms((m_ln.get('blood') or {}).get('median_ms'))} ms | "
        f"{_fmt_ms((m_ln.get('python') or {}).get('median_ms'))} ms | {_fmt_x(m_ln.get('speedup_median_x'))} |"
    )
    m_wf = mcp.get("workflow_3step", {})
    add(
        f"| **3-Step Form Workflow** (1 `batch` vs 3 `act`) | {_fmt_ms((m_wf.get('blood_batch') or {}).get('median_ms'))} ms (1 RT) | "
        f"{_fmt_ms((m_wf.get('python_3x_act') or {}).get('median_ms'))} ms (3 RTs) | {_fmt_x(m_wf.get('speedup_median_x'))} |"
    )
    b_idle_ws = (ram.get("blood") or {}).get("idle", {}).get("working_set_mb")
    p_idle_ws = (ram.get("python") or {}).get("idle", {}).get("working_set_mb")
    b_peak_ws = (ram.get("blood") or {}).get("peak", {}).get("working_set_mb")
    p_peak_ws = (ram.get("python") or {}).get("peak", {}).get("working_set_mb")
    add(
        f"| **Idle RAM (Working Set)** | {b_idle_ws if b_idle_ws is not None else 'n/a'} MB | "
        f"{p_idle_ws if p_idle_ws is not None else 'n/a'} MB | {_fmt_x(ram['ratios'].get('idle_working_set_x'))} less ({_fmt_pct(ram['ratios'].get('idle_working_set_reduction_pct'))}) |"
    )
    add(
        f"| **Peak RAM (Working Set, {report['config']['ram_ops']} mixed ops)** | {b_peak_ws if b_peak_ws is not None else 'n/a'} MB | "
        f"{p_peak_ws if p_peak_ws is not None else 'n/a'} MB | {_fmt_x(ram['ratios'].get('peak_working_set_x'))} less ({_fmt_pct(ram['ratios'].get('peak_working_set_reduction_pct'))}) |"
    )
    dist = code["distribution"]
    add(
        f"| **Runtime Disk Footprint** | {dist['blood_binary_mb']:.2f} MB (1 exe, 0 deps) | "
        f"{dist['python_venv_mb']:.2f} MB ({dist['python_installed_dist_count']} pkgs) | "
        f"{_fmt_x(dist.get('footprint_reduction_x'))} smaller ({_fmt_pct(dist.get('footprint_reduction_pct'))}) |"
    )
    obs_diff = erg["observations"]["blood_look_diff_unchanged"]
    obs_py = erg["observations"]["python_look_full"]
    add(
        f"| **Smart `look(diff_only)` Payload** | {obs_diff.get('median_text_bytes', 'n/a')} B (~{obs_diff.get('est_tokens', 'n/a')} tok) | "
        f"{obs_py.get('median_text_bytes', 'n/a')} B (~{obs_py.get('est_tokens', 'n/a')} tok) | "
        f"{_fmt_x(obs_diff.get('vs_python_full_ratio_x'))} fewer tokens ({_fmt_pct(obs_diff.get('vs_python_full_reduction_pct'))}) |"
    )
    if parity.get("status") == "loaded":
        sb = parity["shared_summary"]["blood"]
        sp = parity["shared_summary"]["python"]
        eb = parity["blood_exclusive_summary"]
        add(
            f"| **Shared Parity & Red-Team Suite** | {sb['passed']}/{sb['total']} pass ({sb['mistake_rate_pct']}% err) | "
            f"{sp['passed']}/{sp['total']} pass ({sp['mistake_rate_pct']}% err) | "
            f"+{eb['passed']}/{eb['total']} Blood-exclusive tests |"
        )
    add("")

    # --- Host & Run Metadata ---
    add("## Test Environment & Run Configuration")
    add("")
    add("| Property | Value |")
    add("| --- | --- |")
    add(f"| Run ID | `{report['run_id']}` |")
    add(f"| Timestamp | `{host['captured_at']}` |")
    add(f"| OS | `{host['platform']}` |")
    add(f"| CPU | `{host['cpu']}` ({host['logical_cpus']} logical processors) |")
    add(f"| System RAM | {host['total_ram_gb']} GB |")
    add(f"| Blood Server | `{host['blood_executable']}` (`{host['blood_version']}`) |")
    add(f"| Python Server | Python `{host['python_version']}` (`-m bettercomputeruse.server`) |")
    add(f"| Fixture | `tests/fixtures/win32_window.py` (native Win32, Job Object kill-on-close) |")
    add(f"| Samples | Cold-start: {report['config']['cold_samples']}, Backend: {report['config']['backend_samples']}, MCP: {report['config']['mcp_samples']}, RAM workload: {report['config']['ram_ops']} ops |")
    add("")

    # --- Section 1: Cold-Start ---
    add("## 1. Cold-Start + MCP Handshake Latency")
    add("")
    add(
        "Measures full wall-clock time from process spawn through `initialize`, `notifications/initialized`, "
        "`tools/list`, `targets`, and clean EOF shutdown. Alternating starting order each round."
    )
    add("")
    add("| Implementation | Verified | Median (ms) | p95 (ms) | Mean (ms) | Range (ms) | Speedup |")
    add("| --- | :---: | ---: | ---: | ---: | ---: | ---: |")
    cb, cp = cold["blood"], cold["python"]
    add(
        f"| **Blood (`bcu.exe`)** | {cb['ok']}/{cb['attempted']} | {_fmt_ms(cb.get('median_ms'))} | "
        f"{_fmt_ms(cb.get('p95_ms'))} | {_fmt_ms(cb.get('mean_ms'))} | {_fmt_range(cb)} | {_fmt_x(cold.get('speedup_median_x'))} |"
    )
    add(
        f"| **Python (`-m bettercomputeruse.server`)** | {cp['ok']}/{cp['attempted']} | {_fmt_ms(cp.get('median_ms'))} | "
        f"{_fmt_ms(cp.get('p95_ms'))} | {_fmt_ms(cp.get('mean_ms'))} | {_fmt_range(cp)} | 1.00x |"
    )
    add("")
    bp, pp = cb.get("phase_medians_ms") or {}, cp.get("phase_medians_ms") or {}
    if bp and pp:
        add("### Cold-Start Phase Breakdown (Medians)")
        add("")
        add("| Phase | Blood (ms) | Python (ms) | Speedup |")
        add("| --- | ---: | ---: | ---: |")
        for phase_key, phase_label in (
            ("spawn_to_init_ms", "Spawn -> `initialize`"),
            ("tools_list_ms", "`tools/list`"),
            ("targets_ms", "`targets`"),
            ("shutdown_ms", "Clean EOF shutdown"),
        ):
            add(
                f"| {phase_label} | {_fmt_ms(bp.get(phase_key))} | {_fmt_ms(pp.get(phase_key))} | "
                f"{_fmt_x(speedup_ratio(pp.get(phase_key), bp.get(phase_key)))} |"
            )
        add("")

    # --- Section 2: Raw Windows Backend ---
    add("## 2. Raw Windows Backend Latency (Same Live HWND)")
    add("")
    add(
        f"Direct backend benchmarks executed against the exact same live fixture window (`HWND={backend['hwnd']}`), "
        f"1 untimed warmup + {backend['samples_per_metric']} rotated rounds each, with Win32 `WM_GETTEXT` ground-truth checks."
    )
    add("")
    add("| Metric | Blood Median (ms) | Blood p95 (ms) | Blood Range (ms) | Python Median (ms) | Python p95 (ms) | Python Range (ms) | Speedup |")
    add("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for m_name in BACKEND_METRIC_NAMES:
        row = backend["metrics"][m_name]
        bm, pm = row["blood"], row["python"]
        add(
            f"| `{m_name}` | {_fmt_ms(bm.get('median_ms'))} | {_fmt_ms(bm.get('p95_ms'))} | {_fmt_range(bm)} | "
            f"{_fmt_ms(pm.get('median_ms'))} | {_fmt_ms(pm.get('p95_ms'))} | {_fmt_range(pm)} | {_fmt_x(row.get('speedup_median_x'))} |"
        )
    add("")

    # --- Section 3: End-to-End MCP Tool Latency ---
    add("## 3. End-to-End MCP Tool Latency (Live Stdio JSON-RPC)")
    add("")
    add("### Shared MCP Tools & 3-Step Workflow")
    add("")
    add("| Benchmark | Blood Median (ms) | Blood p95 (ms) | Python Median (ms) | Python p95 (ms) | Speedup | Verified (B / P) |")
    add("| --- | ---: | ---: | ---: | ---: | ---: | :---: |")
    tool_labels = {
        "targets": "`targets`",
        "look_never": "`look(image=\"never\")`",
        "look_always": "`look(image=\"always\")` (PNG+B64)",
        "act_set": "`act(action=\"set\")` (confirmed)",
        "act_press_save": "`act(action=\"press\" Save)` (confirmed)",
    }
    for key, label in tool_labels.items():
        row = mcp["shared_tools"].get(key)
        if not row:
            continue
        bm, pm = row["blood"], row["python"]
        add(
            f"| {label} | {_fmt_ms(bm.get('median_ms'))} | {_fmt_ms(bm.get('p95_ms'))} | "
            f"{_fmt_ms(pm.get('median_ms'))} | {_fmt_ms(pm.get('p95_ms'))} | "
            f"{_fmt_x(row.get('speedup_median_x'))} | {bm['ok']}/{bm['attempted']} / {pm['ok']}/{pm['attempted']} |"
        )
    if m_wf:
        bb, ppw = m_wf["blood_batch"], m_wf["python_3x_act"]
        add(
            f"| **3-step form workflow** (`batch` vs 3× `act`) | {_fmt_ms(bb.get('median_ms'))} | {_fmt_ms(bb.get('p95_ms'))} | "
            f"{_fmt_ms(ppw.get('median_ms'))} | {_fmt_ms(ppw.get('p95_ms'))} | "
            f"{_fmt_x(m_wf.get('speedup_median_x'))} | {bb['ok']}/{bb['attempted']} / {ppw['ok']}/{ppw['attempted']} |"
        )
    add("")

    add("### Blood-Exclusive Smart `look` Modes")
    add("")
    add("| Mode | Verified | Median (ms) | p95 (ms) | Range (ms) |")
    add("| --- | :---: | ---: | ---: | ---: |")
    smart_labels = {
        "look_filter_buttons": "`look(filter={role:\"Button\", actionable_only:true})`",
        "look_diff_only_unchanged": "`look(diff_only=true)` (unchanged state)",
        "look_diff_only_changed": "`look(diff_only=true)` (after state change)",
        "look_som_overlay": "`look(image=\"always\", som=true)` (Set-of-Mark PNG)",
    }
    for key, label in smart_labels.items():
        s = mcp["blood_smart_look"].get(key)
        if not s:
            continue
        add(
            f"| {label} | {s['ok']}/{s['attempted']} | {_fmt_ms(s.get('median_ms'))} | "
            f"{_fmt_ms(s.get('p95_ms'))} | {_fmt_range(s)} |"
        )
    add("")

    # --- Section 4: RAM / Memory ---
    add("## 4. RAM / Memory Usage (`GetProcessMemoryInfo`)")
    add("")
    add(
        f"Measured via Win32 `PROCESS_MEMORY_COUNTERS_EX` on fresh dedicated server processes: "
        f"idle right after `initialize` + `targets`, and peak across {report['config']['ram_ops']} mixed "
        f"`look(image=\"always\")` + `act` calls."
    )
    add("")
    add("| Metric | Blood (MB) | Python (MB) | Reduction Ratio | Savings |")
    add("| --- | ---: | ---: | ---: | ---: |")
    bi = (ram.get("blood") or {}).get("idle") or {}
    pi = (ram.get("python") or {}).get("idle") or {}
    bp_m = (ram.get("blood") or {}).get("peak") or {}
    pp_m = (ram.get("python") or {}).get("peak") or {}
    rr = ram["ratios"]
    add(f"| Idle Working Set | {bi.get('working_set_mb', 'n/a')} | {pi.get('working_set_mb', 'n/a')} | {_fmt_x(rr.get('idle_working_set_x'))} | {_fmt_pct(rr.get('idle_working_set_reduction_pct'))} |")
    add(f"| Idle Private Usage | {bi.get('private_mb', 'n/a')} | {pi.get('private_mb', 'n/a')} | {_fmt_x(rr.get('idle_private_x'))} | {_fmt_pct(rr.get('idle_private_reduction_pct'))} |")
    add(f"| Peak Working Set | {bp_m.get('working_set_mb', 'n/a')} | {pp_m.get('working_set_mb', 'n/a')} | {_fmt_x(rr.get('peak_working_set_x'))} | {_fmt_pct(rr.get('peak_working_set_reduction_pct'))} |")
    add(f"| Peak Private / Commit | {bp_m.get('private_mb', 'n/a')} | {pp_m.get('private_mb', 'n/a')} | {_fmt_x(rr.get('peak_private_x'))} | {_fmt_pct(rr.get('peak_private_reduction_pct'))} |")
    add("")

    # --- Section 5: Code Size, Disk Footprint & Dependencies ---
    add("## 5. Code Size, Disk Footprint & Dependencies")
    add("")
    bp_src = code["source"]["blood_production"]
    bt_src = code["source"]["blood_tests"]
    py_src = code["source"]["python_production"]
    add("| Metric | Blood (`blood/`) | Python (`src/bettercomputeruse/` + `.venv`) |")
    add("| --- | ---: | ---: |")
    add(f"| Production Source Files | {bp_src['file_count']} (`*.blood`) | {py_src['file_count']} (`*.py`) |")
    add(f"| Production LOC (non-blank / total) | {bp_src['lines_non_blank']:,} / {bp_src['lines_total']:,} | {py_src['lines_non_blank']:,} / {py_src['lines_total']:,} |")
    add(f"| Production Source Size | {bp_src['kb']:.1f} KB | {py_src['kb']:.1f} KB |")
    add(f"| Unit Test Files in `blood/src/` | {bt_src['file_count']} ({bt_src['lines_non_blank']:,} non-blank LOC) | Separate `tests/` directory |")
    add(f"| Runtime Artifact Size | **{dist['blood_binary_mb']:.2f} MB** (`bcu.exe`, 1 file) | **{dist['python_venv_mb']:.2f} MB** (`.venv`, {dist['python_venv_file_count']:,} files) |")
    add(f"| External Runtime Packages | **0** (Windows OS DLLs only) | **{dist['python_direct_runtime_dep_count']}** direct / **{dist['python_installed_dist_count']}** installed in `.venv` |")
    add(f"| Disk Footprint Reduction | {_fmt_x(dist.get('footprint_reduction_x'))} smaller ({_fmt_pct(dist.get('footprint_reduction_pct'))}) | Baseline |")
    add("")

    # --- Section 6: Agent Ergonomics & Token / Payload Efficiency ---
    add("## 6. Agent Ergonomics & Token / Payload Efficiency")
    add("")
    add("Estimated tokens use `UTF-8 JSON payload bytes / 4.0`.")
    add("")
    add("| Scenario | Text Payload (B) | Est. Tokens | Wire Total (B) | Round-Trips | vs Python Baseline |")
    add("| --- | ---: | ---: | ---: | :---: | ---: |")
    obs = erg["observations"]
    wf_e = erg["workflow_3step"]
    for label, row, pct_key in (
        ("Python `look(image=\"never\")` (full)", obs["python_look_full"], None),
        ("Blood `look(image=\"never\")` (full)", obs["blood_look_full"], "vs_python_full_reduction_pct"),
        ("Blood `look(filter={Button, actionable})`", obs["blood_look_filter"], "vs_python_full_reduction_pct"),
        ("Blood `look(diff_only=true)` (unchanged)", obs["blood_look_diff_unchanged"], "vs_python_full_reduction_pct"),
        ("Blood `look(diff_only=true)` (1 change)", obs["blood_look_diff_changed"], "vs_python_full_reduction_pct"),
        ("Python 3-step workflow (3× `act`)", wf_e["python_3x_act"], None),
        ("Blood 3-step workflow (1× `batch`, compact)", wf_e["blood_batch_compact"], "vs_python_text_reduction_pct"),
    ):
        delta_txt = "Baseline" if pct_key is None else _fmt_pct(row.get(pct_key))
        add(
            f"| {label} | {row.get('median_text_bytes', 'n/a')} | {row.get('est_tokens', 'n/a')} | "
            f"{row.get('median_total_wire_bytes', 'n/a')} | {row.get('round_trips', 'n/a')} | {delta_txt} |"
        )
    add("")

    add("### Feature & Capability Matrix")
    add("")
    add("| Capability | Blood (`bcu.exe`) | Python (`bettercomputeruse`) |")
    add("| --- | --- | --- |")
    for feat in FEATURE_MATRIX:
        add(f"| {feat['capability']} | {feat['blood']} | {feat['python']} |")
    add("")

    # --- Section 7: Correctness & Mistake Rate ---
    add("## 7. Correctness & Mistake Rates")
    add("")
    if parity.get("status") == "loaded":
        sb = parity["shared_summary"]["blood"]
        sp = parity["shared_summary"]["python"]
        eb = parity["blood_exclusive_summary"]
        add(f"Integrated from `{parity['path']}`.")
        add("")
        add("| Suite | Blood Pass | Blood Mistakes | Python Pass | Python Mistakes |")
        add("| --- | :---: | :---: | :---: | :---: |")
        add(
            f"| Shared Parity & Red-Team ({sb['total']} tests) | **{sb['passed']}/{sb['total']}** | "
            f"{sb['failed']} ({sb['mistake_rate_pct']}%) | **{sp['passed']}/{sp['total']}** | "
            f"{sp['failed']} ({sp['mistake_rate_pct']}%) |"
        )
        add(
            f"| Blood-Exclusive New Capabilities ({eb['total']} tests) | **{eb['passed']}/{eb['total']}** | "
            f"{eb['failed']} ({eb['mistake_rate_pct']}%) | n/a | n/a |"
        )
        add("")
        if parity["shared_tests"]:
            add("### Per-Test Parity Breakdown")
            add("")
            add("| Test | Blood | Python | Notes |")
            add("| --- | :---: | :---: | --- |")
            for r in parity["shared_tests"]:
                b_ico = "PASS" if r["blood_ok"] is True else ("FAIL" if r["blood_ok"] is False else "n/a")
                p_ico = "PASS" if r["python_ok"] is True else ("FAIL" if r["python_ok"] is False else "n/a")
                note = "; ".join(x for x in (r.get("blood_error"), r.get("python_error")) if x)
                add(f"| `{r['name']}` | {b_ico} | {p_ico} | {note} |")
            add("")
        if parity["blood_exclusive_tests"]:
            add("### Blood-Exclusive Capability Tests")
            add("")
            add("| Test | Blood | Notes |")
            add("| --- | :---: | --- |")
            for r in parity["blood_exclusive_tests"]:
                b_ico = "PASS" if r["blood_ok"] is True else ("FAIL" if r["blood_ok"] is False else "n/a")
                add(f"| `{r['name']}` | {b_ico} | {r.get('blood_error') or ''} |")
            add("")
    else:
        add(
            "Parity report was not supplied for this run. Run `tools/test_blood_mcp_parity.py --out artifacts/parity_report.json` "
            "and pass `--parity-json artifacts\\parity_report.json` to include automated correctness & mistake-rate tables."
        )
        add("")

    # --- Methodology & Caveats ---
    add("## Methodology & Honest Caveats")
    add("")
    add("- **Same machine, same live fixture:** Every Blood and Python test ran against the exact same native Win32 fixture (`tests/fixtures/win32_window.py`, 12 UIA nodes, 660×520 window) with Job Object kill-on-close cleanup.")
    add("- **Interleaved ordering:** Cold-start and MCP tool benchmarks alternated starting implementation every round (B/P, P/B, ...) and raw backend benchmarks rotated metric order every round to cancel out OS scheduler and cache drift.")
    add("- **Ground-truth gated:** Action benchmarks verified actual Win32 control state via cross-process `WM_GETTEXT` and `BM_GETCHECK`, and image benchmarks verified PNG signatures (`\\x89PNG`) and non-uniform pixels.")
    add("- **Why Blood wins where it wins:**")
    add("  - *Cold-start & RAM:* Blood compiles ahead-of-time to native machine code via LLVM with zero interpreter startup, zero module import cascade (`comtypes`, `PIL`, `numpy`, `mcp`, `pydantic`, `anyio`), and zero GC heap overhead.")
    add("  - *MCP `look(never)` & semantic `act`:* Blood skips expensive GDI `PrintWindow` bitmap capture when no image is requested or needed, whereas Python captures a full window bitmap inside every `_probe`. Both preserve the full 250 ms confirmation settle dwell.")
    add("  - *Multi-step workflows & token usage:* Blood's `batch` collapses 3 sequential JSON-RPC round-trips into 1 call with a compact delta; `filter` and `diff_only` avoid re-sending unchanged accessibility trees.")
    add("- **Honest limits:**")
    add("  - OS-kernel-bound calls (`PrintWindow`, cross-process UIA COM IPC) have a floor set by Windows DWM/UIAutomationCore regardless of implementation language.")
    add("  - Single Windows host and a small 12-node native Win32 fixture; larger Electron/Chromium UIA trees or high-DPI 4K windows will scale differently.")
    add("  - Estimated token counts use the `UTF-8 bytes / 4` heuristic rather than a specific model's BPE tokenizer.")
    add("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Exhaustive head-to-head A/B benchmark: Blood (bcu.exe) vs Python MCP server."
    )
    parser.add_argument(
        "--blood",
        type=Path,
        default=ROOT / "bcu.exe",
        help="Path to compiled Blood binary (default: bcu.exe)",
    )
    parser.add_argument(
        "--python",
        type=str,
        default=sys.executable,
        help="Python executable for the reference server and fixture (default: current sys.executable)",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=10,
        help="Default sample count per metric (default: 10)",
    )
    parser.add_argument("--cold-samples", type=int, default=None, help="Override cold-start sample count")
    parser.add_argument("--backend-samples", type=int, default=None, help="Override raw backend sample count")
    parser.add_argument("--mcp-samples", type=int, default=None, help="Override MCP tool sample count")
    parser.add_argument("--ram-ops", type=int, default=15, help="Number of mixed calls for peak RAM test (default: 15)")
    parser.add_argument("--poll-timeout", type=float, default=2.0, help="Backend observed-state poll timeout in seconds")
    parser.add_argument("--fixture-timeout", type=float, default=600.0, help="Fixture window lifetime timeout in seconds")
    parser.add_argument(
        "--out-json",
        type=Path,
        default=ROOT / "artifacts" / "blood_vs_python.json",
        help="Output JSON report path",
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        default=ROOT / "docs" / "BLOOD-COMPARISON.md",
        help="Output Markdown comparison report path",
    )
    parser.add_argument(
        "--parity-json",
        type=Path,
        default=None,
        help="Optional parity report JSON from tools/test_blood_mcp_parity.py",
    )
    args = parser.parse_args(argv)
    if args.samples < 1:
        parser.error("--samples must be >= 1")
    if args.ram_ops < 1:
        parser.error("--ram-ops must be >= 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    blood_exe = args.blood if args.blood.is_absolute() else (ROOT / args.blood)
    if not blood_exe.is_file():
        print(f"[BLOCKED] Blood binary not found: {blood_exe}", file=sys.stderr)
        return 2

    cold_n = args.cold_samples if args.cold_samples is not None else args.samples
    backend_n = args.backend_samples if args.backend_samples is not None else args.samples
    mcp_n = args.mcp_samples if args.mcp_samples is not None else args.samples

    run_id = uuid.uuid4().hex[:8]
    fixture_title = f"Better Computer Use A/B Benchmark {run_id}"
    env = make_server_env()
    blood_cmd = [str(blood_exe)]
    python_cmd = [args.python, "-m", "bettercomputeruse.server"]

    print(f"[start] run_id={run_id} blood={blood_exe} python={args.python}", flush=True)
    print(f"[start] samples: cold={cold_n}, backend={backend_n}, mcp={mcp_n}, ram_ops={args.ram_ops}", flush=True)

    report: dict[str, Any] = {
        "harness": "tools/compare_blood_vs_python.py",
        "run_id": run_id,
        "config": {
            "cold_samples": cold_n,
            "backend_samples": backend_n,
            "mcp_samples": mcp_n,
            "ram_ops": args.ram_ops,
            "poll_timeout_s": args.poll_timeout,
            "fixture_timeout_s": args.fixture_timeout,
        },
        "host": host_specs(blood_exe, args.python),
        "fixture": None,
        "cold_start": None,
        "raw_backend": None,
        "mcp_tools": None,
        "memory": None,
        "code_and_footprint": None,
        "ergonomics_and_tokens": None,
        "parity": None,
        "cleanup": None,
        "finished_at": None,
    }

    fixture = FixtureProcess(args.python, timeout_s=args.fixture_timeout, title=fixture_title)
    exit_code = 0
    try:
        info = fixture.start()
        hwnd = int(info["hwnd"])
        controls = {str(k): int(v) for k, v in info["controls"].items()}
        report["fixture"] = {
            "pid": info.get("pid"),
            "hwnd": hwnd,
            "title": info.get("title"),
            "window_rect": info.get("window_rect"),
            "client": info.get("client"),
            "control_count": len(controls),
        }
        print(f"[fixture] ready pid={info.get('pid')} hwnd={hwnd} rect={info.get('window_rect')}", flush=True)

        # 1. Cold-start + MCP handshake
        report["cold_start"] = run_cold_start_section(blood_cmd, python_cmd, env, cold_n, fixture_title)

        # 2. Raw Windows backend latency
        report["raw_backend"] = run_raw_backend_section(
            blood_exe, hwnd, controls, backend_n, args.poll_timeout, run_id
        )

        # 3 & 6. End-to-End MCP tool latency + token/payload efficiency
        mcp_sec, erg_sec = run_mcp_tools_section(
            blood_cmd, python_cmd, env, hwnd, controls, fixture_title, mcp_n, run_id
        )
        report["mcp_tools"] = mcp_sec
        report["ergonomics_and_tokens"] = erg_sec

        # 4. RAM / Memory usage
        report["memory"] = run_memory_section(
            blood_cmd, python_cmd, env, hwnd, controls, fixture_title, args.ram_ops, run_id
        )

        # 5. Code size, disk footprint & dependencies
        report["code_and_footprint"] = run_code_and_footprint_section(blood_exe)

        # 7. Parity / correctness integration
        parity_path = None
        if args.parity_json is not None:
            parity_path = args.parity_json if args.parity_json.is_absolute() else (ROOT / args.parity_json)
        report["parity"] = load_parity_report(parity_path)

    except Exception as exc:
        print(f"[ERROR] Benchmark failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc()
        report["fatal_error"] = f"{type(exc).__name__}: {exc}"
        exit_code = 1
    finally:
        report["cleanup"] = fixture.stop()
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        cleanup = report["cleanup"] or {}
        if cleanup.get("alive_after_stop") or cleanup.get("window_owner_alive_after_stop"):
            print(f"[WARN] Fixture cleanup reported live process: {cleanup}", file=sys.stderr)
            exit_code = 1

    # Write JSON report
    out_json = args.out_json if args.out_json.is_absolute() else (ROOT / args.out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\n[output] JSON report written to {out_json}", flush=True)

    # Write Markdown report (if all core sections completed)
    if all(
        report.get(k) is not None
        for k in ("cold_start", "raw_backend", "mcp_tools", "memory", "code_and_footprint", "ergonomics_and_tokens", "parity")
    ):
        out_md = args.out_md if args.out_md.is_absolute() else (ROOT / args.out_md)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        md_text = render_markdown_report(report)
        out_md.write_text(md_text, encoding="utf-8")
        print(f"[output] Markdown report written to {out_md}", flush=True)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
