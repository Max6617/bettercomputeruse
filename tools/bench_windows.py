"""Absolute latency benchmark for the shipped Windows backends.

Run from the repository root:

    .venv\\Scripts\\python.exe tools\\bench_windows.py --samples 7

The harness waits for src/bettercomputeruse/uia.py, capture.py, and win32.py
to exist, launches only tests/fixtures/win32_window.py (with its own timeout
and a Job Object kill-on-close binding), imports those real modules, and
reports per-run values, median, and range for five backend metrics. It makes
no comparison against other implementations and claims no speedup.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import platform
import queue
import statistics
import subprocess
import sys
import threading
import time
import traceback
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
MODULE_DIR = SRC / "bettercomputeruse"
FIXTURE = ROOT / "tests" / "fixtures" / "win32_window.py"
MODULE_FILES = ("uia.py", "capture.py", "win32.py")
MIN_SAMPLES = 5

if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_WM_GETTEXT = 0x000D

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_kernel32.GetExitCodeProcess.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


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


class Blocker(RuntimeError):
    """A required module, API, or fixture behavior is missing or broken."""


class SetupError(RuntimeError):
    """A fixture precondition for one sample could not be established."""


def control_text(hwnd: int) -> str:
    """Ground truth straight from the fixture control, via cross-process WM_GETTEXT.

    GetWindowTextW is not used here: for an EDIT control owned by another
    process it returns the stale creation caption instead of the live text.
    """
    buf = ctypes.create_unicode_buffer(4096)
    copied = _user32.SendMessageW(hwnd, _WM_GETTEXT, 4096, ctypes.cast(buf, ctypes.c_void_p).value)
    if copied <= 0:
        return ""
    return buf.value[: int(copied)]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def wait_for_modules(timeout_s: float, interval_s: float = 2.0) -> list[str]:
    deadline = time.monotonic() + timeout_s
    last_missing: list[str] | None = None
    while True:
        missing = [name for name in MODULE_FILES if not (MODULE_DIR / name).is_file()]
        if not missing:
            return []
        if missing != last_missing:
            remaining = max(0.0, deadline - time.monotonic())
            print(f"[wait] missing backend modules: {', '.join(missing)} ({remaining:.0f}s left)", flush=True)
            last_missing = missing
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return missing
        time.sleep(min(interval_s, remaining))


@dataclass
class Sample:
    ms: float | None = None
    ok: bool = False
    error: str | None = None
    detail: str = ""
    status: str | None = None


@dataclass
class Metric:
    name: str
    fn: Callable[["Bench", int], Sample]
    measures: str
    verifies: str


@dataclass
class Bench:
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


class FixtureProcess:
    """Owns exactly one child: the project's win32_window.py fixture."""

    def __init__(self, timeout_s: float, title: str):
        self.timeout_s = timeout_s
        self.title = title
        self.proc: subprocess.Popen[str] | None = None
        self.info: dict[str, Any] = {}
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._job: Any = None
        self.job_attached = False
        self.job_note = ""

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
        except Exception as exc:  # cleanup still falls back to terminate/kill
            self._job = None
            self.job_attached = False
            self.job_note = f"{type(exc).__name__}: {exc}"

    def _pump(self, stream: Any) -> None:
        try:
            for line in stream:
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def start(self, ready_timeout_s: float = 30.0) -> None:
        if not FIXTURE.is_file():
            raise Blocker(f"fixture is missing: {FIXTURE}")
        cmd = [
            sys.executable,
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
        self._attach_job()
        threading.Thread(target=self._pump, args=(self.proc.stdout,), daemon=True).start()
        deadline = time.monotonic() + ready_timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Blocker(f"fixture did not print READY within {ready_timeout_s}s")
            try:
                line = self._lines.get(timeout=min(0.25, remaining))
            except queue.Empty:
                code = self.proc.poll()
                if code is not None:
                    raise Blocker(f"fixture exited before READY (exit {code}): {self._stderr_tail()}")
                continue
            if line is None:
                raise Blocker(f"fixture closed stdout before READY (exit {self.proc.poll()}): {self._stderr_tail()}")
            if line.startswith("READY "):
                self.info = json.loads(line[len("READY "):])
                return

    def _stderr_tail(self, limit: int = 2000) -> str:
        if self.proc is None or self.proc.stderr is None:
            return ""
        if self.proc.poll() is None:
            return "(stderr not read while fixture is running)"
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
            deadline = time.monotonic() + 3.0
            while pid_alive(owner_pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            report["window_owner_alive_after_stop"] = pid_alive(owner_pid)
        return report


def node_by_rid(read: Any, runtime_id: tuple[int, ...]) -> Any | None:
    for node in read.nodes:
        if node.runtime_id == runtime_id:
            return node
    return None


def outcome_status(outcome: Any) -> str:
    return (
        f"sent={outcome.sent} via={outcome.via!r} error={outcome.error!r} "
        f"uncertain={outcome.uncertain}"
    )


def outcome_ok(outcome: Any, via: str) -> bool:
    return (
        outcome.sent is True
        and outcome.via == via
        and outcome.error is None
        and outcome.uncertain is False
    )


def prepare_status(b: Bench, target: str) -> None:
    """Untimed fixture setup. Reset uses the backend; ground truth is Win32 text."""
    status_hwnd = b.controls["status_label"]
    if control_text(status_hwnd) != target:
        outcome = b.engine.dispatch(b.hwnd, b.reset_rid, "press")
        if not outcome_ok(outcome, "InvokePattern"):
            raise SetupError(f"Reset dispatch returned {outcome_status(outcome)}")
    deadline = time.perf_counter() + b.poll_timeout
    while True:
        if control_text(status_hwnd) == target:
            break
        if time.perf_counter() >= deadline:
            raise SetupError(
                f"status label did not become {target!r} within {b.poll_timeout}s "
                f"(is {control_text(status_hwnd)!r})"
            )
        time.sleep(0.002)
    read = b.engine.read_window(b.hwnd)
    node = node_by_rid(read, b.status_rid)
    if node is None or node.name != target:
        raise SetupError(f"UIA read after setup does not show status {target!r}: {node!r}")


def metric_read(b: Bench, index: int) -> Sample:
    t0 = time.perf_counter()
    try:
        read = b.engine.read_window(b.hwnd)
    except Exception as exc:
        return Sample(ok=False, error=f"read_window raised {type(exc).__name__}: {exc}")
    ms = (time.perf_counter() - t0) * 1000.0
    problems: list[str] = []
    if read.error:
        problems.append(f"read.error={read.error!r}")
    if not read.complete:
        problems.append("read.complete is False")
    if read.unreadable:
        problems.append(f"read.unreadable={read.unreadable}")
    names = [n.name for n in read.nodes]
    for required in ("Save", "Do nothing", "Reset", "Name"):
        if required not in names:
            problems.append(f"missing {required!r} in returned node names")
    direct_status = control_text(b.controls["status_label"])
    status_node = node_by_rid(read, b.status_rid)
    if status_node is None or status_node.name != direct_status:
        problems.append(
            f"UIA status node {getattr(status_node, 'name', None)!r} != Win32 text {direct_status!r}"
        )
    direct_name = control_text(b.controls["name_edit"])
    edit_node = node_by_rid(read, b.edit_rid)
    if edit_node is None or (edit_node.value or "") != direct_name:
        problems.append(
            f"UIA edit value {getattr(edit_node, 'value', None)!r} != Win32 text {direct_name!r}"
        )
    if len(read.nodes) < 10:
        problems.append(f"only {len(read.nodes)} nodes in the fixture window tree")
    return Sample(
        ms=ms,
        ok=not problems,
        error="; ".join(problems) or None,
        detail=(
            f"nodes={len(read.nodes)} scanned={read.scanned} unreadable={read.unreadable} "
            f"complete={read.complete} status={direct_status!r} edit_value={edit_node.value!r}"
            if not problems
            else f"nodes={len(read.nodes)} scanned={read.scanned} unreadable={read.unreadable}"
        ),
    )


def metric_capture(b: Bench, index: int) -> Sample:
    t0 = time.perf_counter()
    try:
        image, method = b.capture_mod.capture_window(b.hwnd)
    except Exception as exc:
        return Sample(ok=False, error=f"capture_window raised {type(exc).__name__}: {exc}")
    ms = (time.perf_counter() - t0) * 1000.0
    problems: list[str] = []
    if image.size != b.expected_size:
        problems.append(f"image size {image.size} != fixture window rect {b.expected_size}")
    info = b.win32_mod.get_window_info(b.hwnd)
    if info is None:
        problems.append("win32.get_window_info returned None for the live fixture")
    elif (info.rect.w, info.rect.h) != image.size:
        problems.append(f"image size {image.size} != live window rect {(info.rect.w, info.rect.h)}")
    lo, hi = image.convert("L").getextrema()
    if lo == hi:
        problems.append("captured image is uniform (blank)")
    if method not in ("PrintWindow", "PrintWindow(2)"):
        problems.append(f"unexpected capture method {method!r}")
    return Sample(
        ms=ms,
        ok=not problems,
        error="; ".join(problems) or None,
        detail=f"size={image.width}x{image.height} mode={image.mode} method={method} luma=[{lo},{hi}]",
    )


def metric_invoke_saved(b: Bench, index: int) -> Sample:
    prepare_status(b, "Ready")
    t0 = time.perf_counter()
    outcome = b.engine.dispatch(b.hwnd, b.save_rid, "press")
    observed: float | None = None
    status_name: str | None = None
    deadline = time.perf_counter() + b.poll_timeout
    while True:
        read = b.engine.read_window(b.hwnd)
        node = node_by_rid(read, b.status_rid)
        status_name = None if node is None else node.name
        if status_name == "Saved":
            observed = time.perf_counter()
            break
        if time.perf_counter() >= deadline:
            break
    if observed is None:
        return Sample(
            ok=False,
            error=(
                f"Saved not observed within {b.poll_timeout}s; "
                f"dispatch={outcome_status(outcome)}; last_status={status_name!r}"
            ),
            status=outcome_status(outcome),
        )
    ms = (observed - t0) * 1000.0
    problems: list[str] = []
    if not outcome_ok(outcome, "InvokePattern"):
        problems.append(f"dispatch returned {outcome_status(outcome)}")
    direct = control_text(b.controls["status_label"])
    if direct != "Saved":
        problems.append(f"ground truth status label is {direct!r}, expected 'Saved'")
    return Sample(
        ms=ms,
        ok=not problems,
        error="; ".join(problems) or None,
        detail=f"first_observed_uia_status={status_name!r} win32_status={direct!r}",
        status=outcome_status(outcome),
    )


def metric_value_set(b: Bench, index: int) -> Sample:
    payload = f"bench {b.run_id} #{index:02d}"
    t0 = time.perf_counter()
    outcome = b.engine.dispatch(b.hwnd, b.edit_rid, "set", text=payload)
    observed: float | None = None
    node_value: str | None = None
    deadline = time.perf_counter() + b.poll_timeout
    while True:
        read = b.engine.read_window(b.hwnd)
        node = node_by_rid(read, b.edit_rid)
        node_value = None if node is None else node.value
        if node_value == payload:
            observed = time.perf_counter()
            break
        if time.perf_counter() >= deadline:
            break
    if observed is None:
        return Sample(
            ok=False,
            error=(
                f"value readback {payload!r} not observed within {b.poll_timeout}s; "
                f"dispatch={outcome_status(outcome)}; last_value={node_value!r}"
            ),
            status=outcome_status(outcome),
        )
    ms = (observed - t0) * 1000.0
    problems: list[str] = []
    if not outcome_ok(outcome, "ValuePattern"):
        problems.append(f"dispatch returned {outcome_status(outcome)}")
    direct = control_text(b.controls["name_edit"])
    if direct != payload:
        problems.append(f"ground truth edit text is {direct!r}, expected {payload!r}")
    return Sample(
        ms=ms,
        ok=not problems,
        error="; ".join(problems) or None,
        detail=f"readback_via_uia={node_value!r} win32_text_matches={direct == payload}",
        status=outcome_status(outcome),
    )


def metric_noop(b: Bench, index: int) -> Sample:
    prepare_status(b, "Ready")
    status_before = control_text(b.controls["status_label"])
    edit_before = control_text(b.controls["name_edit"])
    t0 = time.perf_counter()
    outcome = b.engine.dispatch(b.hwnd, b.noop_rid, "press")
    ms = (time.perf_counter() - t0) * 1000.0
    status = outcome_status(outcome)
    problems: list[str] = []
    if not outcome_ok(outcome, "InvokePattern"):
        problems.append(f"dispatch returned {status}")
    # The fixture's "Do nothing" button has no handler: a delivered invoke and a
    # silently dropped one look identical on screen. State must stay unchanged;
    # only the DispatchOutcome reports that InvokePattern.Invoke returned.
    status_after = control_text(b.controls["status_label"])
    edit_after = control_text(b.controls["name_edit"])
    if status_after != status_before:
        problems.append(f"status label changed {status_before!r} -> {status_after!r}; fixture's no-op was not a no-op")
    if edit_after != edit_before:
        problems.append(f"name edit changed {edit_before!r} -> {edit_after!r}; fixture's no-op was not a no-op")
    if not b.win32_mod.is_window(b.hwnd):
        problems.append("fixture window is not alive after the no-op invoke")
    read = b.engine.read_window(b.hwnd)
    node = node_by_rid(read, b.status_rid)
    if node is None or node.name != status_before:
        problems.append(
            f"UIA status node after no-op is {getattr(node, 'name', None)!r}, expected unchanged {status_before!r}"
        )
    return Sample(
        ms=ms,
        ok=not problems,
        error="; ".join(problems) or None,
        detail=(
            f"ground_truth_unchanged=True status_win32={status_after!r} edit_win32={edit_after!r} "
            f"window_alive=True; the 'Do nothing' button has no fixture handler, so state alone "
            f"cannot prove delivery; read_nodes={len(read.nodes)}"
        ),
        status=status,
    )


METRICS: tuple[Metric, ...] = (
    Metric(
        name="uia_cached_read",
        fn=metric_read,
        measures="UIAEngine.read_window(hwnd) on the COM worker (cached CacheRequest read of the whole ControlView)",
        verifies="complete, zero unreadable, required names present, UIA status/edit values equal direct Win32 WM_GETTEXT",
    ),
    Metric(
        name="window_capture",
        fn=metric_capture,
        measures="capture.capture_window(hwnd) returning (PIL image, method), including its PrintWindow/GDI work",
        verifies="image size equals live GetWindowRect and fixture rect, non-uniform pixels, method is PrintWindow or PrintWindow(2)",
    ),
    Metric(
        name="invoke_to_observed_saved",
        fn=metric_invoke_saved,
        measures="UIAEngine.dispatch(hwnd, save_runtime_id, 'press') then tight read_window polling until status reads 'Saved'",
        verifies="DispatchOutcome sent via InvokePattern without error; Win32 status text 'Saved' at first observation",
    ),
    Metric(
        name="value_set_to_readback",
        fn=metric_value_set,
        measures="UIAEngine.dispatch(hwnd, edit_runtime_id, 'set', text=unique) then tight read_window polling until value equals the payload",
        verifies="DispatchOutcome sent via ValuePattern without error; Win32 edit text equals payload at first observation",
    ),
    Metric(
        name="noop_invoke",
        fn=metric_noop,
        measures="UIAEngine.dispatch(hwnd, noop_runtime_id, 'press') only; return status recorded per run",
        verifies="DispatchOutcome says sent via InvokePattern; Win32 and UIA status/edit text and the window are unchanged (the fixture's 'Do nothing' button has no handler)",
    ),
)


def run_engine_section(b: Bench, fixture_info: dict[str, Any], samples: int, report: dict[str, Any]) -> None:
    """Optional: time Engine.act's default press path, kept apart from backend metrics."""
    section: dict[str, Any] = {
        "samples": samples,
        "measures": (
            "Engine.list_targets + Engine.look to bind the Save ref (untimed), then time "
            "Engine.act(target, action='press', ref=save_ref) with default wait_ms until ToolResult returns"
        ),
        "verifies": "payload ok, verdict confirmed or changed, via InvokePattern; Win32 WM_GETTEXT status label is 'Saved'",
        "metrics": {},
        "error": None,
    }
    report["engine_default_act"] = section
    try:
        from bettercomputeruse import engine as engine_mod
    except Exception as exc:
        section["error"] = f"engine module not importable: {type(exc).__name__}: {exc}"
        print(f"[engine] skipped: {section['error']}")
        return
    eng = None
    try:
        title = fixture_info.get("title")
        eng = engine_mod.Engine()
        targets = eng.list_targets().payload
        matches = [w for w in targets.get("windows", []) if w.get("title") == title]
        if len(matches) != 1:
            raise Blocker(f"engine.list_targets matched {len(matches)} windows titled {title!r}")
        target = matches[0]["target"]
        out: list[Sample] = []
        for r in range(samples):
            try:
                prepare_status(b, "Ready")
                look = eng.look(target)
                nodes = look.payload.get("nodes") or []
                save_nodes = [
                    n for n in nodes if n.get("name") == "Save" and "invoke" in (n.get("actions") or ())
                ]
                if len(save_nodes) != 1:
                    raise Blocker(f"engine.look returned {len(save_nodes)} Save refs")
                save_ref = save_nodes[0]["ref"]
                t0 = time.perf_counter()
                result = eng.act(target, action="press", ref=save_ref)
                ms = (time.perf_counter() - t0) * 1000.0
                payload = result.payload
                verdict = payload.get("verdict")
                via = payload.get("via")
                direct = control_text(b.controls["status_label"])
                ok = (
                    bool(payload.get("ok"))
                    and verdict in ("confirmed", "changed")
                    and via == "InvokePattern"
                    and direct == "Saved"
                )
                reason = None if ok else (
                    f"verdict={verdict!r} via={via!r} status={direct!r} claim_met={payload.get('claim_met')!r}"
                )
                sample = Sample(
                    ms=ms,
                    ok=ok,
                    error=reason,
                    status=(
                        f"verdict={verdict} claim_met={payload.get('claim_met')} "
                        f"probes={payload.get('probes')} elapsed_ms={payload.get('elapsed_ms')}"
                    ),
                    detail=(
                        f"verdict={verdict} via={via} probes={payload.get('probes')} "
                        f"elapsed_ms={payload.get('elapsed_ms')} win32_status={direct!r}"
                    ),
                )
                out.append(sample)
                state = f"verdict={verdict} ok={ok}" + ("" if ok else f" ERROR: {reason}")
                print(f"[engine {r + 1}/{samples}] act(press Save): {ms:.3f} ms {state}", flush=True)
            except Exception as exc:
                out.append(Sample(ok=False, error=f"{type(exc).__name__}: {exc}"))
                print(f"[engine {r + 1}/{samples}] ERROR: {type(exc).__name__}: {exc}", flush=True)
        summary = summarize(out)
        summary["statuses"] = sorted({s.status for s in out if s.status})
        summary["details"] = sorted({s.detail for s in out if s.ok and s.detail})
        summary["measures"] = section["measures"]
        summary["verifies"] = section["verifies"]
        section["metrics"]["engine_act_press_save_default"] = summary
    except Exception as exc:
        section["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[engine] skipped/failed: {section['error']}")
    finally:
        if eng is not None:
            try:
                eng.close()
            except Exception as exc:
                print(f"[engine] close raised {type(exc).__name__}: {exc}")


def rotate(items: tuple[Metric, ...], offset: int) -> list[Metric]:
    k = offset % len(items)
    return list(items[k:]) + list(items[:k])


def discover(b: Bench) -> None:
    read = b.engine.read_window(b.hwnd)
    if read.error or not read.nodes:
        raise Blocker(
            f"UI Automation baseline read failed: error={read.error!r} nodes={len(read.nodes)}"
        )
    nodes = list(read.nodes)

    def one(predicate: Callable[[Any], bool], what: str) -> Any:
        hits = [n for n in nodes if predicate(n)]
        if len(hits) != 1:
            names = [n.name for n in nodes]
            raise Blocker(
                f"fixture contract: expected exactly one {what}, found {len(hits)} among {names!r}"
            )
        return hits[0]

    save = one(lambda n: n.name == "Save" and "invoke" in n.patterns, 'button "Save" with invoke')
    noop = one(lambda n: n.name == "Do nothing" and "invoke" in n.patterns, 'button "Do nothing" with invoke')
    reset = one(lambda n: n.name == "Reset" and "invoke" in n.patterns, 'button "Reset" with invoke')
    status_text = control_text(b.controls["status_label"])
    status = one(
        lambda n: n.role == "Text" and n.name == status_text,
        f"text node whose name equals the status label text {status_text!r}",
    )
    edits = [
        n
        for n in nodes
        if n.role == "Edit"
        and "value" in n.patterns
        and not n.password
        and n.value_readonly is False
    ]
    preferred = [n for n in edits if n.value == "initial name"] or [n for n in edits if n.name == "Name"]
    if len(preferred) != 1:
        raise Blocker(
            "fixture contract: could not identify the name edit "
            f"(edits: {[(n.name, n.value) for n in edits]!r})"
        )
    edit = preferred[0]
    info = b.win32_mod.get_window_info(b.hwnd)
    if info is None:
        raise Blocker("win32.get_window_info returned None for the fixture window")
    b.save_rid = save.runtime_id
    b.noop_rid = noop.runtime_id
    b.reset_rid = reset.runtime_id
    b.status_rid = status.runtime_id
    b.edit_rid = edit.runtime_id
    b.expected_size = (info.rect.w, info.rect.h)
    print(
        "[discover] save=%s noop=%s reset=%s status=%s edit=%s window=%dx%d"
        % (
            save.runtime_id,
            noop.runtime_id,
            reset.runtime_id,
            status.runtime_id,
            edit.runtime_id,
            info.rect.w,
            info.rect.h,
        ),
        flush=True,
    )


def run_metric(b: Bench, metric: Metric, index: int) -> Sample:
    try:
        return metric.fn(b, index)
    except SetupError as exc:
        return Sample(ok=False, error=f"setup failed: {exc}")
    except Exception as exc:
        return Sample(
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
            detail=traceback.format_exc(limit=3)[-400:],
        )


def summarize(samples: list[Sample]) -> dict[str, Any]:
    ok = [s for s in samples if s.ok and s.ms is not None]
    values = [float(s.ms) for s in ok]
    errors = [s for s in samples if not s.ok]
    out: dict[str, Any] = {
        "attempted": len(samples),
        "ok": len(ok),
        "errors": len(errors),
        "per_run_ms": [
            {"run": i + 1, "ms": None if s.ms is None else round(s.ms, 4), "ok": s.ok, "error": s.error}
            for i, s in enumerate(samples)
        ],
    }
    if values:
        out["median_ms"] = round(statistics.median(values), 4)
        out["min_ms"] = round(min(values), 4)
        out["max_ms"] = round(max(values), 4)
    return out


def host_facts() -> dict[str, Any]:
    facts: dict[str, Any] = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "processor": platform.processor(),
        "cpu_count": __import__("os").cpu_count(),
        "cwd": str(Path.cwd()),
    }
    return facts


def run(args: argparse.Namespace) -> int:
    run_id = uuid.uuid4().hex[:8]
    title = f"Better Computer Use Benchmark {run_id}"
    report: dict[str, Any] = {
        "harness": "tools/bench_windows.py",
        "run_id": run_id,
        "command": [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
        "host": host_facts(),
        "samples_per_metric": args.samples,
        "warmup_per_metric": 1,
        "poll_timeout_s": args.poll_timeout,
        "fixture_timeout_s": args.fixture_timeout,
        "claim": (
            "On this one Windows host and this one native fixture, each backend metric has the "
            "reported absolute latency (median and range over N interleaved samples). No "
            "cross-implementation or cross-project comparison and no speedup claim is made."
        ),
        "module_files": {},
        "blockers": [],
        "metrics": {},
        "warmup": {},
        "cleanup": None,
        "finished_at": None,
    }

    print(f"[config] samples={args.samples} warmup=1/metric poll_timeout={args.poll_timeout}s run_id={run_id}")
    print(f"[config] host python={report['host']['python']} platform={report['host']['platform']!r} cpus={report['host']['cpu_count']}")
    print(f"[config] fixture={FIXTURE}")

    missing = wait_for_modules(args.wait_modules)
    if missing:
        message = f"blocked: backend module(s) still missing after {args.wait_modules}s wait: {', '.join(missing)}"
        report["blockers"].append(message)
        print(f"[BLOCKED] {message}")
        _emit_json(args, report)
        return 2

    for name in MODULE_FILES:
        report["module_files"][name] = sha256_file(MODULE_DIR / name)

    try:
        import bettercomputeruse.capture as capture_mod
        import bettercomputeruse.uia as uia_mod
        import bettercomputeruse.win32 as win32_mod
    except Exception as exc:
        message = f"blocked: importing backend modules failed: {type(exc).__name__}: {exc}"
        report["blockers"].append(message)
        print(f"[BLOCKED] {message}")
        traceback.print_exc()
        _emit_json(args, report)
        return 2

    needed = {
        "uia.UIAEngine": hasattr(uia_mod, "UIAEngine"),
        "capture.capture_window": callable(getattr(capture_mod, "capture_window", None)),
        "win32.get_window_info": callable(getattr(win32_mod, "get_window_info", None)),
        "win32.enable_dpi_awareness": callable(getattr(win32_mod, "enable_dpi_awareness", None)),
    }
    absent = [label for label, present in needed.items() if not present]
    if absent:
        message = f"blocked: backend API(s) missing: {', '.join(absent)}"
        report["blockers"].append(message)
        print(f"[BLOCKED] {message}")
        _emit_json(args, report)
        return 2

    fixture = FixtureProcess(timeout_s=args.fixture_timeout, title=title)
    exit_code = 1
    engine: Any = None
    bench: Bench | None = None
    samples: dict[str, list[Sample]] = {m.name: [] for m in METRICS}
    try:
        fixture.start()
        info = fixture.info
        hwnd = int(info["hwnd"])
        controls = {str(k): int(v) for k, v in info["controls"].items()}
        for required_control in ("status_label", "name_edit", "save_button", "noop_button", "reset_button"):
            if required_control not in controls:
                raise Blocker(f"fixture READY payload lacks control {required_control!r}")
        print(
            f"[fixture] pid={info.get('pid')} hwnd={hwnd} title={info.get('title')!r} "
            f"window_rect={info.get('window_rect')} client={info.get('client')}"
        )
        win32_mod.enable_dpi_awareness()
        engine = uia_mod.UIAEngine()
        bench = Bench(
            engine=engine,
            capture_mod=capture_mod,
            win32_mod=win32_mod,
            hwnd=hwnd,
            controls=controls,
            poll_timeout=args.poll_timeout,
            run_id=run_id,
        )
        discover(bench)

        report["fixture"] = {
            "pid": info.get("pid"),
            "hwnd": hwnd,
            "title": info.get("title"),
            "window_rect": info.get("window_rect"),
            "client": info.get("client"),
            "control_count": len(controls),
        }

        print("[warmup] one untimed call of each metric")
        for metric in METRICS:
            warm = run_metric(bench, metric, -1)
            report["warmup"][metric.name] = {
                "ok": warm.ok,
                "ms": None if warm.ms is None else round(warm.ms, 4),
                "error": warm.error,
                "status": warm.status,
            }
            state = "ok" if warm.ok else f"FAILED: {warm.error}"
            print(f"[warmup] {metric.name}: {state}")
        try:
            prepare_status(bench, "Ready")
        except Exception as exc:
            print(f"[warmup] note: could not return the window to 'Ready' after warmup: {exc}")

        for r in range(args.samples):
            for metric in rotate(METRICS, r):
                sample = run_metric(bench, metric, r)
                samples[metric.name].append(sample)
                ms_text = "n/a" if sample.ms is None else f"{sample.ms:.3f} ms"
                state = "ok" if sample.ok else f"ERROR: {sample.error}"
                print(f"[run {r + 1}/{args.samples}] {metric.name}: {ms_text} {state}", flush=True)

        for metric in METRICS:
            summary = summarize(samples[metric.name])
            statuses = sorted({s.status for s in samples[metric.name] if s.status})
            details = sorted({s.detail for s in samples[metric.name] if s.ok and s.detail})
            summary["statuses"] = statuses
            summary["details"] = details
            summary["measures"] = metric.measures
            summary["verifies"] = metric.verifies
            report["metrics"][metric.name] = summary

        if args.engine:
            run_engine_section(bench, report.get("fixture", {}), args.samples, report)

        failed_metrics = [
            m.name
            for m in METRICS
            if report["metrics"][m.name]["ok"] != args.samples or report["metrics"][m.name]["errors"] != 0
        ]
        if failed_metrics:
            report["blockers"].append(
                "metrics with errors or fewer than "
                f"{args.samples} verified samples: {', '.join(failed_metrics)}"
            )
            exit_code = 1
        else:
            exit_code = 0
    except Blocker as exc:
        message = f"blocked: {exc}"
        report["blockers"].append(message)
        print(f"[BLOCKED] {message}")
        exit_code = 2
    except Exception as exc:
        message = f"harness error: {type(exc).__name__}: {exc}"
        report["blockers"].append(message)
        print(f"[BLOCKED] {message}")
        traceback.print_exc()
        exit_code = 1
    finally:
        # Stop the fixture first so a stuck COM call cannot keep the child alive.
        report["cleanup"] = fixture.stop()
        if engine is not None:
            try:
                engine.close()
            except Exception as exc:
                print(f"[cleanup] engine.close() raised {type(exc).__name__}: {exc}")
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        cleanup = report["cleanup"] or {}
        if cleanup.get("alive_after_stop") or cleanup.get("window_owner_alive_after_stop"):
            report["blockers"].append(
                "fixture process still alive after cleanup: "
                f"launcher={cleanup.get('pid')} window_owner={cleanup.get('window_owner_pid')}"
            )
            exit_code = 1

    print("\n== RESULTS (absolute latency, one host, one fixture; no ranking) ==")
    for metric in METRICS:
        summary = report["metrics"].get(metric.name)
        if not summary:
            print(f"\n[{metric.name}] no samples")
            continue
        print(f"\n[{metric.name}]")
        print(f"  measures: {metric.measures}")
        print(f"  verifies: {metric.verifies}")
        print(f"  N={summary['ok']}/{summary['attempted']} verified, errors={summary['errors']}")
        if "median_ms" in summary:
            print(
                f"  median={summary['median_ms']:.3f} ms  range=[{summary['min_ms']:.3f}, "
                f"{summary['max_ms']:.3f}] ms"
            )
        runs = ", ".join(
            "n/a" if run["ms"] is None else f"{run['ms']:.3f}" for run in summary["per_run_ms"]
        )
        print(f"  per-run ms: {runs}")
        for status in summary.get("statuses", []):
            print(f"  return status: {status}")
        for detail in summary.get("details", [])[:1]:
            print(f"  ground truth: {detail}")
        for run in summary["per_run_ms"]:
            if not run["ok"]:
                print(f"  error (run {run['run']}): {run['error']}")

    engine_section = report.get("engine_default_act")
    if engine_section is not None:
        print("\n== OPTIONAL ENGINE SECTION (separate from backend timings; default Engine.act path) ==")
        summary = engine_section.get("metrics", {}).get("engine_act_press_save_default")
        if summary:
            print("[engine_act_press_save_default]")
            print(f"  measures: {engine_section.get('measures')}")
            print(f"  verifies: {engine_section.get('verifies')}")
            print(f"  N={summary['ok']}/{summary['attempted']} verified, errors={summary['errors']}")
            if "median_ms" in summary:
                print(
                    f"  median={summary['median_ms']:.3f} ms  range=[{summary['min_ms']:.3f}, "
                    f"{summary['max_ms']:.3f}] ms"
                )
            runs = ", ".join(
                "n/a" if run["ms"] is None else f"{run['ms']:.3f}" for run in summary["per_run_ms"]
            )
            print(f"  per-run ms: {runs}")
            for status in summary.get("statuses", []):
                print(f"  return status: {status}")
            for detail in summary.get("details", [])[:1]:
                print(f"  ground truth: {detail}")
            for run in summary["per_run_ms"]:
                if not run["ok"]:
                    print(f"  error (run {run['run']}): {run['error']}")
        elif engine_section.get("error"):
            print(f"  not measured: {engine_section['error']}")

    print("\n[cleanup]")
    print("  " + json.dumps(report["cleanup"], ensure_ascii=False))
    if report["blockers"]:
        print("\n[BLOCKERS]")
        for message in report["blockers"]:
            print("  - " + message)
    print(f"\n[verdict] exit_code={exit_code} samples_per_metric={args.samples}")

    _emit_json(args, report)
    return exit_code


def _emit_json(args: argparse.Namespace, report: dict[str, Any]) -> None:
    path = getattr(args, "json", None)
    if not path:
        return
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if str(path) == "-":
        print("\n== JSON ==")
        print(text)
    else:
        Path(path).write_text(text + "\n", encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--samples", type=int, default=7, help="timed samples per metric (minimum 5, default 7)")
    parser.add_argument(
        "--wait-modules",
        type=float,
        default=480.0,
        help="seconds to wait for uia.py, capture.py, win32.py to exist (default 480)",
    )
    parser.add_argument("--fixture-timeout", type=float, default=240.0, help="fixture --timeout seconds (default 240)")
    parser.add_argument(
        "--poll-timeout",
        type=float,
        default=2.0,
        help="seconds allowed for each observed-state wait (default 2.0)",
    )
    parser.add_argument("--json", type=str, default=None, help="optional path for a JSON report ('-' prints JSON)")
    parser.add_argument(
        "--engine",
        action="store_true",
        help="also measure the optional default Engine.act('press') path in a separate section",
    )
    args = parser.parse_args(argv)
    if args.samples < MIN_SAMPLES:
        parser.error(f"--samples must be at least {MIN_SAMPLES}")
    if args.wait_modules < 0 or args.fixture_timeout <= 0 or args.poll_timeout <= 0:
        parser.error("timeouts must be positive")
    return args


def main() -> int:
    return run(parse_args())


if __name__ == "__main__":
    sys.exit(main())
