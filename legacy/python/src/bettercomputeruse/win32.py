"""Native Win32 window facts, foreground handoff, and real input injection.

Geometry is reported in physical screen pixels. Call ``enable_dpi_awareness``
once per process before trusting rectangles or absolute pointer coordinates.
"""

from __future__ import annotations

import ctypes
import operator
import os
import time
from ctypes import wintypes

from .domain import Rect, WindowInfo

__all__ = [
    "enable_dpi_awareness",
    "list_windows",
    "get_window_info",
    "is_window",
    "get_foreground_hwnd",
    "is_foreground",
    "activate_window",
    "ensure_foreground",
    "window_at_point",
    "integrity_differs",
    "send_click",
    "send_keys",
    "send_text",
    "is_secure_desktop",
]

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
HANDLE = wintypes.HANDLE
HWND = wintypes.HWND
BOOL = wintypes.BOOL
DWORD = wintypes.DWORD
UINT = wintypes.UINT

_GA_ROOT = 2
_DWMWA_CLOAKED = 14
_SW_RESTORE = 9
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25
_SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN = 76, 77
_SM_CXVIRTUALSCREEN, _SM_CYVIRTUALSCREEN = 78, 79
_SM_CXSCREEN, _SM_CYSCREEN = 0, 1
_VK_SHIFT, _VK_CONTROL, _VK_MENU = 0x10, 0x11, 0x12
_VK_RETURN = 0x0D
_VK_DELETE = 0x2E
_EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}

_dpi_aware = False
_own_integrity_checked = False
_own_integrity_rid: int | None = None


# ---------------------------------------------------------------------------
# ctypes plumbing


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", DWORD),
        ("dwFlags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", DWORD), ("u", _INPUTUNION)]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", DWORD)]


class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
    _fields_ = [("Label", _SID_AND_ATTRIBUTES)]


_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_UNICODE = 0x0004
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_ABSOLUTE = 0x8000
_MOUSEEVENTF_VIRTUALDESK = 0x4000

_WNDENUMPROC = ctypes.WINFUNCTYPE(BOOL, HWND, wintypes.LPARAM)


def _proto(dll, name, argtypes, restype=BOOL):
    fn = getattr(dll, name)
    fn.argtypes = argtypes
    fn.restype = restype
    return fn


_SetProcessDpiAwarenessContext = _proto(_user32, "SetProcessDpiAwarenessContext", [ctypes.c_void_p])
_GetThreadDpiAwarenessContext = _proto(_user32, "GetThreadDpiAwarenessContext", [], ctypes.c_void_p)
_AreDpiAwarenessContextsEqual = _proto(
    _user32, "AreDpiAwarenessContextsEqual", [ctypes.c_void_p, ctypes.c_void_p]
)
_EnumWindows = _proto(_user32, "EnumWindows", [_WNDENUMPROC, wintypes.LPARAM])
_IsWindow = _proto(_user32, "IsWindow", [HWND])
_IsWindowVisible = _proto(_user32, "IsWindowVisible", [HWND])
_IsIconic = _proto(_user32, "IsIconic", [HWND])
_GetWindowTextLengthW = _proto(_user32, "GetWindowTextLengthW", [HWND], ctypes.c_int)
_GetWindowTextW = _proto(_user32, "GetWindowTextW", [HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int)
_GetWindowRect = _proto(_user32, "GetWindowRect", [HWND, ctypes.POINTER(wintypes.RECT)])
_GetWindowThreadProcessId = _proto(_user32, "GetWindowThreadProcessId", [HWND, ctypes.POINTER(DWORD)], DWORD)
_GetForegroundWindow = _proto(_user32, "GetForegroundWindow", [], HWND)
_GetAncestor = _proto(_user32, "GetAncestor", [HWND, UINT], HWND)
_WindowFromPoint = _proto(_user32, "WindowFromPoint", [wintypes.POINT], HWND)
_ShowWindow = _proto(_user32, "ShowWindow", [HWND, ctypes.c_int])
_AttachThreadInput = _proto(_user32, "AttachThreadInput", [DWORD, DWORD, BOOL])
_BringWindowToTop = _proto(_user32, "BringWindowToTop", [HWND])
_SetForegroundWindow = _proto(_user32, "SetForegroundWindow", [HWND])
_SetCursorPos = _proto(_user32, "SetCursorPos", [ctypes.c_int, ctypes.c_int])
_GetCursorPos = _proto(_user32, "GetCursorPos", [ctypes.POINTER(wintypes.POINT)])
_GetSystemMetrics = _proto(_user32, "GetSystemMetrics", [ctypes.c_int], ctypes.c_int)
_MapVirtualKeyW = _proto(_user32, "MapVirtualKeyW", [UINT, UINT], UINT)
_VkKeyScanW = _proto(_user32, "VkKeyScanW", [wintypes.WCHAR], ctypes.c_short)
_GetAsyncKeyState = _proto(_user32, "GetAsyncKeyState", [ctypes.c_int], ctypes.c_short)
_OpenInputDesktop = _proto(_user32, "OpenInputDesktop", [DWORD, BOOL, DWORD], HANDLE)
_CloseDesktop = _proto(_user32, "CloseDesktop", [HANDLE])
_GetUserObjectInformationW = _proto(
    _user32,
    "GetUserObjectInformationW",
    [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD)],
)
_SendInput = _proto(_user32, "SendInput", [UINT, ctypes.POINTER(_INPUT), ctypes.c_int], UINT)

_DwmGetWindowAttribute = _proto(
    _dwmapi, "DwmGetWindowAttribute", [HWND, DWORD, ctypes.c_void_p, DWORD], ctypes.c_long
)

_CloseHandle = _proto(_kernel32, "CloseHandle", [HANDLE])
_GetCurrentThreadId = _proto(_kernel32, "GetCurrentThreadId", [], DWORD)
_GetCurrentProcess = _proto(_kernel32, "GetCurrentProcess", [], HANDLE)
_OpenProcess = _proto(_kernel32, "OpenProcess", [DWORD, BOOL, DWORD], HANDLE)
_QueryFullProcessImageNameW = _proto(
    _kernel32, "QueryFullProcessImageNameW", [HANDLE, DWORD, wintypes.LPWSTR, ctypes.POINTER(DWORD)]
)
_OpenProcessToken = _proto(_advapi32, "OpenProcessToken", [HANDLE, DWORD, ctypes.POINTER(HANDLE)])
_GetTokenInformation = _proto(
    _advapi32, "GetTokenInformation", [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD)]
)
_GetSidSubAuthorityCount = _proto(_advapi32, "GetSidSubAuthorityCount", [ctypes.c_void_p], ctypes.POINTER(ctypes.c_ubyte))
_GetSidSubAuthority = _proto(_advapi32, "GetSidSubAuthority", [ctypes.c_void_p, DWORD], ctypes.POINTER(DWORD))


# ---------------------------------------------------------------------------
# DPI and window facts


def enable_dpi_awareness() -> bool:
    """Make this process per-monitor-v2 DPI aware, once. Returns True on success."""
    global _dpi_aware
    if _dpi_aware:
        return True
    ctypes.set_last_error(0)
    if _SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
        _dpi_aware = True
        return True
    err = ctypes.get_last_error()
    if err == 5:  # ERROR_ACCESS_DENIED: awareness was already set, verify it is v2
        try:
            current = _GetThreadDpiAwarenessContext()
            if current and _AreDpiAwarenessContextsEqual(current, ctypes.c_void_p(-4)):
                _dpi_aware = True
                return True
        except Exception:
            pass
    detail = ctypes.FormatError(err).strip() if err else "already set to another mode"
    raise RuntimeError(f"could not enable per-monitor-v2 DPI awareness (winerror {err}: {detail})")


def _window_title(hwnd: int) -> str:
    length = _GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    copied = _GetWindowTextW(hwnd, buf, length + 1)
    return buf.value[:copied] if copied > 0 else buf.value


def _is_cloaked(hwnd: int) -> bool:
    cloaked = DWORD(0)
    try:
        hr = _DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    except Exception:
        return False
    return hr == 0 and bool(cloaked.value)


def _pid_for_hwnd(hwnd: int) -> int:
    pid = DWORD(0)
    if not _GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return 0
    return int(pid.value)


def _process_basename(pid: int) -> str:
    if pid <= 0:
        return ""
    handle = _OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = DWORD(len(buf))
        if not _QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value)
    finally:
        _CloseHandle(handle)


def _token_integrity_rid(process_handle: int) -> int | None:
    token = HANDLE()
    if not _OpenProcessToken(process_handle, _TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        needed = DWORD(0)
        _GetTokenInformation(token, _TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not _GetTokenInformation(token, _TOKEN_INTEGRITY_LEVEL, buf, needed.value, ctypes.byref(needed)):
            return None
        label = ctypes.cast(buf, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
        sid = label.Label.Sid
        if not sid:
            return None
        count_ptr = _GetSidSubAuthorityCount(sid)
        if not count_ptr:
            return None
        count = int(count_ptr.contents.value)
        if count <= 0:
            return None
        rid_ptr = _GetSidSubAuthority(sid, count - 1)
        if not rid_ptr:
            return None
        return int(rid_ptr.contents.value)
    finally:
        _CloseHandle(token)


def _own_integrity() -> int | None:
    global _own_integrity_checked, _own_integrity_rid
    if not _own_integrity_checked:
        try:
            _own_integrity_rid = _token_integrity_rid(_GetCurrentProcess())
        except Exception:
            _own_integrity_rid = None
        _own_integrity_checked = True
    return _own_integrity_rid


def _integrity_rid_for_pid(pid: int) -> int | None:
    if pid <= 0:
        return None
    handle = _OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        return _token_integrity_rid(handle)
    finally:
        _CloseHandle(handle)


def _target_is_higher_integrity(pid: int, own_rid: int | None, cache: dict[int, int | None] | None = None) -> bool:
    if own_rid is None:
        return True
    if cache is not None and pid in cache:
        rid = cache[pid]
    else:
        try:
            rid = _integrity_rid_for_pid(pid)
        except Exception:
            rid = None
        if cache is not None:
            cache[pid] = rid
    return rid is None or rid > own_rid


def _get_rect(hwnd: int) -> Rect | None:
    rc = wintypes.RECT()
    if not _GetWindowRect(hwnd, ctypes.byref(rc)):
        return None
    w, h = rc.right - rc.left, rc.bottom - rc.top
    if w <= 0 or h <= 0:
        return None
    return Rect(rc.left, rc.top, w, h)


def _foreground_raw() -> int:
    try:
        return int(_GetForegroundWindow() or 0)
    except Exception:
        return 0


def get_foreground_hwnd() -> int:
    return _foreground_raw()


def is_window(hwnd: int) -> bool:
    try:
        return bool(hwnd) and bool(_IsWindow(int(hwnd)))
    except Exception:
        return False


def is_foreground(hwnd: int) -> bool:
    try:
        return bool(hwnd) and int(hwnd) == _foreground_raw()
    except Exception:
        return False


def _window_info_for(hwnd: int, own_rid: int | None, cache: dict[int, int | None] | None) -> WindowInfo | None:
    if not _IsWindowVisible(hwnd) or _is_cloaked(hwnd):
        return None
    title = _window_title(hwnd)
    if not title.strip():
        return None
    rect = _get_rect(hwnd)
    if rect is None:
        return None
    pid = _pid_for_hwnd(hwnd)
    return WindowInfo(
        hwnd=hwnd,
        pid=pid,
        process=_process_basename(pid),
        title=title,
        rect=rect,
        foreground=hwnd == _foreground_raw(),
        minimized=bool(_IsIconic(hwnd)),
        elevated=_target_is_higher_integrity(pid, own_rid, cache),
    )


def list_windows() -> list[WindowInfo]:
    """Named, visible, uncloaked top-level windows in Z-order."""
    enable_dpi_awareness()
    handles: list[int] = []

    @_WNDENUMPROC
    def _collect(hwnd, _lparam):
        handles.append(int(hwnd))
        return True

    _EnumWindows(_collect, 0)
    own_rid = _own_integrity()
    cache: dict[int, int | None] = {}
    windows: list[WindowInfo] = []
    for hwnd in handles:
        try:
            info = _window_info_for(hwnd, own_rid, cache)
        except Exception:
            info = None
        if info is not None:
            windows.append(info)
    return windows


def get_window_info(hwnd: int) -> WindowInfo | None:
    """Fresh facts for a live top-level window, or None if it is gone or hidden."""
    enable_dpi_awareness()
    try:
        hwnd = int(hwnd)
        if hwnd <= 0 or not _IsWindow(hwnd):
            return None
        root = _GetAncestor(hwnd, _GA_ROOT)
        if not root or int(root) != hwnd:
            return None
        return _window_info_for(hwnd, _own_integrity(), None)
    except Exception:
        return None


def integrity_differs(hwnd: int) -> bool:
    """True when the window's process has higher integrity than ours, or is unreadable."""
    try:
        hwnd = int(hwnd)
        if hwnd <= 0 or not _IsWindow(hwnd):
            return True
        pid = _pid_for_hwnd(hwnd)
        return _target_is_higher_integrity(pid, _own_integrity())
    except Exception:
        return True


def window_at_point(screen_x: int, screen_y: int) -> int | None:
    """Root top-level window under a physical screen point, or None."""
    enable_dpi_awareness()
    pt = wintypes.POINT(int(screen_x), int(screen_y))
    found = _WindowFromPoint(pt)
    if not found:
        return None
    root = _GetAncestor(found, _GA_ROOT)
    return int(root or found) or None


# ---------------------------------------------------------------------------
# Foreground handoff


def _request_foreground(hwnd: int) -> None:
    fg = _foreground_raw()
    current_thread = _GetCurrentThreadId()
    target_thread = _GetWindowThreadProcessId(hwnd, None)
    fg_thread = _GetWindowThreadProcessId(fg, None) if fg else 0
    attached: list[int] = []

    def attach(thread: int) -> None:
        if thread and thread != current_thread and thread not in attached:
            if _AttachThreadInput(current_thread, thread, True):
                attached.append(thread)

    try:
        attach(fg_thread)
        attach(target_thread)
        _BringWindowToTop(hwnd)
        _SetForegroundWindow(hwnd)
    finally:
        for thread in reversed(attached):
            _AttachThreadInput(current_thread, thread, False)


def activate_window(hwnd: int, timeout_ms: int = 800) -> bool:
    """Restore and foreground a window through the normal input queue, then verify."""
    try:
        hwnd = int(hwnd)
        if hwnd <= 0 or not _IsWindow(hwnd):
            return False
        if _foreground_raw() == hwnd:
            return True
        if integrity_differs(hwnd):
            return False
        timeout_ms = int(timeout_ms)
        if _IsIconic(hwnd):
            _ShowWindow(hwnd, _SW_RESTORE)
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while True:
            if _foreground_raw() == hwnd:
                return True
            _request_foreground(hwnd)
            settle_until = min(deadline, time.monotonic() + 0.08)
            while True:
                if _foreground_raw() == hwnd:
                    return True
                if time.monotonic() >= settle_until:
                    break
                time.sleep(0.008)
            if time.monotonic() >= deadline:
                return _foreground_raw() == hwnd
    except Exception:
        return False


def ensure_foreground(hwnd: int, allow_activate: bool) -> tuple[bool, str]:
    if is_foreground(hwnd):
        return True, "OK"
    if not allow_activate:
        return False, "NEEDS_FOREGROUND"
    if activate_window(hwnd):
        return True, "ACTIVATED"
    return False, "ACTIVATION_FAILED"


# ---------------------------------------------------------------------------
# Pointer and keyboard injection


def _as_int(value, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        return operator.index(value)
    except TypeError:
        raise ValueError(f"{name} must be an integer") from None


def _send_inputs(inputs: list[_INPUT]) -> None:
    if not inputs:
        return
    array = (_INPUT * len(inputs))(*inputs)
    sent = _SendInput(len(inputs), array, ctypes.sizeof(_INPUT))
    if sent != len(inputs):
        err = ctypes.get_last_error()
        detail = f": {ctypes.FormatError(err).strip()}" if err else ""
        raise OSError(err, f"SendInput inserted {sent} of {len(inputs)} events{detail}")


def _mouse_input(flags: int, dx: int = 0, dy: int = 0) -> _INPUT:
    event = _INPUT()
    event.type = _INPUT_MOUSE
    event.u.mi = _MOUSEINPUT(dx, dy, 0, flags, 0, 0)
    return event


def _keyboard_input(vk: int = 0, scan: int = 0, flags: int = 0) -> _INPUT:
    event = _INPUT()
    event.type = _INPUT_KEYBOARD
    event.u.ki = _KEYBDINPUT(vk, scan, flags, 0, 0)
    return event


def _vk_event(vk: int, down: bool) -> _INPUT:
    scan = int(_MapVirtualKeyW(vk, 0)) & 0xFF
    flags = 0 if down else _KEYEVENTF_KEYUP
    if vk in _EXTENDED_VKS:
        flags |= _KEYEVENTF_EXTENDEDKEY
    return _keyboard_input(vk, scan, flags)


def _virtual_screen() -> tuple[int, int, int, int]:
    left = _GetSystemMetrics(_SM_XVIRTUALSCREEN)
    top = _GetSystemMetrics(_SM_YVIRTUALSCREEN)
    width = _GetSystemMetrics(_SM_CXVIRTUALSCREEN)
    height = _GetSystemMetrics(_SM_CYVIRTUALSCREEN)
    if width <= 0 or height <= 0:
        left = top = 0
        width = _GetSystemMetrics(_SM_CXSCREEN) or 1
        height = _GetSystemMetrics(_SM_CYSCREEN) or 1
    return left, top, width, height


def _normalize_axis(position: int, extent: int) -> int:
    if extent <= 1:
        return 0
    return (position * 65535 + (extent - 1) // 2) // (extent - 1)


def _cursor_position() -> tuple[int, int] | None:
    pt = wintypes.POINT()
    if not _GetCursorPos(ctypes.byref(pt)):
        return None
    return int(pt.x), int(pt.y)


def _press_mouse(button: str) -> None:
    down = _MOUSEEVENTF_LEFTDOWN if button == "left" else _MOUSEEVENTF_RIGHTDOWN
    up = _MOUSEEVENTF_LEFTUP if button == "left" else _MOUSEEVENTF_RIGHTUP
    try:
        _send_inputs([_mouse_input(down), _mouse_input(up)])
    except Exception:
        try:
            _send_inputs([_mouse_input(up)])
        except Exception:
            pass
        raise


def send_click(screen_x: int, screen_y: int, button: str = "left", clicks: int = 1) -> None:
    """Move the real cursor to physical screen coordinates and click there."""
    x = _as_int(screen_x, "screen_x")
    y = _as_int(screen_y, "screen_y")
    if not isinstance(button, str) or button.lower() not in ("left", "right"):
        raise ValueError("button must be 'left' or 'right'")
    button = button.lower()
    count = _as_int(clicks, "clicks")
    if count not in (1, 2):
        raise ValueError("clicks must be 1 or 2")
    enable_dpi_awareness()
    vx, vy, vw, vh = _virtual_screen()
    if not (vx <= x < vx + vw and vy <= y < vy + vh):
        raise ValueError(
            f"point ({x}, {y}) is outside the virtual desktop ({vx}, {vy}, {vw}, {vh})"
        )
    if not _SetCursorPos(x, y):
        err = ctypes.get_last_error()
        raise OSError(err, f"SetCursorPos({x}, {y}) failed: {ctypes.FormatError(err).strip()}")
    move = _mouse_input(
        _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK,
        _normalize_axis(x - vx, vw),
        _normalize_axis(y - vy, vh),
    )
    _send_inputs([move])
    landed = _cursor_position()
    if landed != (x, y):
        if landed is None:
            err = ctypes.get_last_error()
            raise OSError(err, "GetCursorPos failed")
        _SetCursorPos(x, y)
        landed = _cursor_position()
    if landed != (x, y):
        raise OSError(0, f"cursor landed at {landed} instead of ({x}, {y}); no button was pressed")
    _press_mouse(button)
    if count == 2:
        time.sleep(0.06)
        _press_mouse(button)


def send_drag(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    button: str = "left",
    duration_ms: int = 300,
    steps: int = 20,
) -> None:
    """Press at one screen point, move in bounded interpolated steps, and release."""
    x1 = _as_int(start_x, "start_x")
    y1 = _as_int(start_y, "start_y")
    x2 = _as_int(end_x, "end_x")
    y2 = _as_int(end_y, "end_y")
    if not isinstance(button, str) or button.lower() not in ("left", "right"):
        raise ValueError("button must be 'left' or 'right'")
    button = button.lower()
    duration_ms = _as_int(duration_ms, "duration_ms")
    steps = _as_int(steps, "steps")
    if not (40 <= duration_ms <= 3000):
        raise ValueError("duration_ms must be between 40 and 3000")
    if not (2 <= steps <= 100):
        raise ValueError("steps must be between 2 and 100")
    enable_dpi_awareness()
    vx, vy, vw, vh = _virtual_screen()
    for x, y in ((x1, y1), (x2, y2)):
        if not (vx <= x < vx + vw and vy <= y < vy + vh):
            raise ValueError(f"point ({x}, {y}) is outside the virtual desktop ({vx}, {vy}, {vw}, {vh})")
    if not _SetCursorPos(x1, y1):
        err = ctypes.get_last_error()
        raise OSError(err, f"SetCursorPos({x1}, {y1}) failed: {ctypes.FormatError(err).strip()}")
    move = _mouse_input(
        _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK,
        _normalize_axis(x1 - vx, vw),
        _normalize_axis(y1 - vy, vh),
    )
    _send_inputs([move])
    landed = _cursor_position()
    if landed != (x1, y1):
        _SetCursorPos(x1, y1)
        landed = _cursor_position()
    if landed != (x1, y1):
        raise OSError(0, f"cursor landed at {landed} instead of ({x1}, {y1}); drag did not start")
    down = _MOUSEEVENTF_LEFTDOWN if button == "left" else _MOUSEEVENTF_RIGHTDOWN
    up = _MOUSEEVENTF_LEFTUP if button == "left" else _MOUSEEVENTF_RIGHTUP
    pressed = False
    try:
        _send_inputs([_mouse_input(down)])
        pressed = True
        for index in range(1, steps + 1):
            fraction = index / steps
            x = round(x1 + (x2 - x1) * fraction)
            y = round(y1 + (y2 - y1) * fraction)
            step_move = _mouse_input(
                _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK,
                _normalize_axis(x - vx, vw),
                _normalize_axis(y - vy, vh),
            )
            _send_inputs([step_move])
            time.sleep(duration_ms / 1000.0 / steps)
    finally:
        if pressed:
            try:
                _send_inputs([_mouse_input(up)])
            except Exception:
                pass


_MODIFIER_VK = {"ctrl": _VK_CONTROL, "alt": _VK_MENU, "shift": _VK_SHIFT}
_MODIFIER_ALIASES = {"ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift"}
_FORBIDDEN_TOKENS = {
    "win", "windows", "super", "meta", "cmd", "command", "os", "lwin", "rwin",
    "leftwin", "rightwin", "winleft", "winright", "windowskey", "winKey".lower(),
}
_NAMED_KEYS = {
    "enter": 0x0D, "return": 0x0D,
    "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09, "space": 0x20,
    "delete": _VK_DELETE, "del": _VK_DELETE,
    "backspace": 0x08, "back": 0x08,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "insert": 0x2D, "ins": 0x2D,
}
_NAMED_KEYS.update({f"f{number}": 0x6F + number for number in range(1, 13)})
_PUNCT_NAMES = {
    "plus": "+", "minus": "-", "comma": ",", "period": ".", "dot": ".",
    "slash": "/", "backslash": "\\", "semicolon": ";", "equals": "=",
    "backtick": "`", "grave": "`", "bracketleft": "[", "bracketright": "]",
    "quote": "'",
}


def _resolve_key(token: str) -> tuple[int, bool]:
    low = token.lower()
    if low in _NAMED_KEYS:
        return _NAMED_KEYS[low], False
    if low in _PUNCT_NAMES:
        token = _PUNCT_NAMES[low]
        low = token
    if len(token) == 1:
        if "a" <= low <= "z":
            return ord(low.upper()), False
        if "0" <= low <= "9":
            return ord(low), False
        code = ord(token)
        if code < 0x20 or code == 0x7F:
            raise ValueError(f"unsupported key {token!r}")
        try:
            scanned = int(_VkKeyScanW(token))
        except Exception:
            raise ValueError(f"unsupported key {token!r}") from None
        if scanned == -1 or scanned == 0xFFFF:
            raise ValueError(f"key {token!r} is not available on the current keyboard layout")
        vk = scanned & 0xFF
        required = (scanned >> 8) & 0xFF
        if required & 0b110:
            raise ValueError(
                f"key {token!r} needs ctrl or alt on this layout; send its base key with explicit modifiers"
            )
        return vk, bool(required & 0b001)
    raise ValueError(f"unsupported key {token!r}")


def _parse_chord(keys: str | list[str]) -> tuple[list[str], int]:
    if isinstance(keys, str):
        raw = keys.strip()
        if not raw:
            raise ValueError("empty key chord")
        if raw.endswith("++"):
            tokens = [part.strip() for part in raw[:-2].split("+")] + ["+"]
        else:
            tokens = [part.strip() for part in raw.split("+")]
    elif isinstance(keys, (list, tuple)):
        tokens = []
        for item in keys:
            if not isinstance(item, str):
                raise ValueError("keys must be strings")
            tokens.append(item.strip())
        if not tokens:
            raise ValueError("empty key chord")
    else:
        raise ValueError("keys must be a chord string or a list of key names")
    if any(not token for token in tokens):
        raise ValueError("empty token in key chord")
    modifiers: set[str] = set()
    key_token: str | None = None
    for token in tokens:
        low = token.lower()
        if low in _FORBIDDEN_TOKENS:
            raise ValueError(f"the {token!r} key is not allowed")
        if low in _MODIFIER_ALIASES:
            modifiers.add(_MODIFIER_ALIASES[low])
            continue
        if key_token is not None:
            raise ValueError("send_keys accepts one non-modifier key per chord")
        key_token = token
    if key_token is None:
        raise ValueError("key chord needs a non-modifier key")
    vk, needs_shift = _resolve_key(key_token)
    if needs_shift:
        modifiers.add("shift")
    if vk == _VK_DELETE and {"ctrl", "alt"} <= modifiers:
        raise ValueError("ctrl+alt+del is not allowed")
    if vk == 0x09 and "alt" in modifiers:  # Alt+Tab and Ctrl+Alt+Tab switch away from the target.
        raise ValueError("alt+tab is not allowed; use window management instead")
    if vk == 0x1B and ({"ctrl", "alt"} & modifiers):  # Ctrl+Esc, Ctrl+Shift+Esc, Alt+Esc.
        raise ValueError("control/alt+escape chords are not allowed")
    if vk == 0x73 and "alt" in modifiers:  # Alt+F4 closes the foreground window.
        raise ValueError("alt+f4 is not allowed; use an explicit close action")
    ordered = [name for name in ("ctrl", "alt", "shift") if name in modifiers]
    return ordered, vk


def _tap_vk(vk: int) -> None:
    down = _vk_event(vk, True)
    up = _vk_event(vk, False)
    try:
        _send_inputs([down, up])
    except Exception:
        try:
            _send_inputs([up])
        except Exception:
            pass
        raise


def validate_keys(keys: str | list[str]) -> None:
    """Validate a chord without touching the desktop or activating a window."""

    _parse_chord(keys)


def send_keys(keys: str | list[str]) -> None:
    """Send one chord: optional ctrl/alt/shift plus exactly one key."""
    modifiers, vk = _parse_chord(keys)
    # Only press and release modifiers the user was not already holding.
    owned: list[str] = []
    for name in modifiers:
        try:
            already = bool(ctypes.windll.user32.GetAsyncKeyState(_MODIFIER_VK[name]) & 0x8000)
        except Exception:
            already = False
        if not already:
            owned.append(name)
    down = [_vk_event(_MODIFIER_VK[name], True) for name in owned]
    up = [_vk_event(_MODIFIER_VK[name], False) for name in reversed(owned)]
    try:
        if down:
            _send_inputs(down)
        _tap_vk(vk)
    finally:
        if down:
            _send_inputs(up)


_MAX_TEXT_UNITS = 4000
_TEXT_BATCH_EVENTS = 128


def _text_code_units(text: str) -> bytes:
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    normalized = text.replace("\r\n", "\n")
    for ch in normalized:
        code = ord(ch)
        if ch == "\n":
            continue
        if code < 0x20 or 0x7F <= code <= 0x9F:
            raise ValueError(
                f"unsupported control character U+{code:04X}; only newlines are accepted by send_text"
            )
    try:
        units = normalized.encode("utf-16-le")
    except UnicodeEncodeError:
        raise ValueError("text contains an unpaired surrogate") from None
    count = len(units) // 2
    if count > _MAX_TEXT_UNITS:
        raise ValueError(f"text is {count} UTF-16 code units; the limit is {_MAX_TEXT_UNITS}")
    return units


def _release_modifiers() -> None:
    vks = (0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x10, 0xA0, 0xA1)
    down = [vk for vk in vks if _GetAsyncKeyState(vk) & 0x8000]
    if not down:
        return
    _send_inputs([_vk_event(vk, False) for vk in down])
    time.sleep(0.02)


def send_text(text: str) -> None:
    """Type Unicode text with real KEYEVENTF_UNICODE input; newline presses Enter."""
    units = _text_code_units(text)
    if not units:
        return
    modifier_vks = (0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x10, 0xA0, 0xA1)
    if any(_GetAsyncKeyState(vk) & 0x8000 for vk in modifier_vks):
        raise RuntimeError("a modifier key is currently held; refusing to type or release the user's key")
    events: list[_INPUT] = []
    for offset in range(0, len(units), 2):
        unit = int.from_bytes(units[offset:offset + 2], "little")
        if unit == 0x0A:
            events.append(_vk_event(_VK_RETURN, True))
            events.append(_vk_event(_VK_RETURN, False))
        else:
            events.append(_keyboard_input(0, unit, _KEYEVENTF_UNICODE))
            events.append(_keyboard_input(0, unit, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP))
    for start in range(0, len(events), _TEXT_BATCH_EVENTS):
        _send_inputs(events[start:start + _TEXT_BATCH_EVENTS])


def validate_text(text: str) -> None:
    """Validate text encoding and length without sending input or focusing a window."""

    _text_code_units(text)


# ---------------------------------------------------------------------------
# Secure desktop heuristic


def is_secure_desktop() -> bool:
    """Best-effort: locked/logon/UAC desktop or an input desktop we cannot open."""
    try:
        desktop = _OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not desktop:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = DWORD(0)
            if _GetUserObjectInformationW(
                desktop, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)  # UOI_NAME
            ):
                name = buf.value
                if name and name.lower() != "default":
                    return True
        finally:
            _CloseDesktop(desktop)
        fg = _foreground_raw()
        if not fg:
            return False
        pid = _pid_for_hwnd(fg)
        if _process_basename(pid).lower() in {"logonui.exe", "consent.exe", "lockapp.exe"}:
            return True
        return False
    except Exception:
        return False
