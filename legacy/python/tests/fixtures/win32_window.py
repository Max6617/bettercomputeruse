"""A small native Win32 window used only by the live tests.

Standard Win32 controls expose real UI Automation patterns. Tkinter does not:
its widgets appear as unnamed TkChild panes, which makes it a useful visual
fallback fixture but not a valid InvokePattern or ValuePattern subject.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
WS_BORDER = 0x00800000
WS_TABSTOP = 0x00010000
ES_AUTOHSCROLL = 0x0080
ES_PASSWORD = 0x0020
BS_AUTOCHECKBOX = 0x0003
SW_SHOWNOACTIVATE = 4
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_APP = 0x8000
BN_CLICKED = 0
TIMEOUT_TIMER = 1
DELAYED_TIMER = 2

ctl_id = 0


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = LRESULT
user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
user32.SetWindowTextW.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE


def _text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--title", default="Better Computer Use Fixture")
    parser.add_argument("--accessibility", choices=("native", "tk"), default="native")
    args = parser.parse_args()

    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    if args.accessibility == "tk":
        return _run_tk(args.timeout, args.title)

    hinstance = kernel32.GetModuleHandleW(None)
    controls: dict[str, int] = {}
    hwnd_box = ctypes.c_void_p()

    @WNDPROC
    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_COMMAND:
            control_id = wparam & 0xFFFF
            code = (wparam >> 16) & 0xFFFF
            if code == BN_CLICKED and control_id == 1001:
                user32.SetWindowTextW(controls["status_label"], "Saved")
            elif code == BN_CLICKED and control_id == 1005:
                user32.SetWindowTextW(controls["status_label"], "Working...")
                user32.SetTimer(hwnd, DELAYED_TIMER, 350, None)
            elif code == BN_CLICKED and control_id == 1006:
                user32.SetWindowTextW(controls["status_label"], "Ready")
            return 0
        if msg == WM_TIMER and wparam == DELAYED_TIMER:
            user32.KillTimer(hwnd, DELAYED_TIMER)
            user32.SetWindowTextW(controls["status_label"], "Saved after delay")
            return 0
        if msg == WM_TIMER and wparam == TIMEOUT_TIMER:
            user32.KillTimer(hwnd, TIMEOUT_TIMER)
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    class_name = f"BetterComputerUseFixture-{int(time.time() * 1000)}"
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = wndproc
    wc.hInstance = hinstance
    wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(32512))
    wc.hbrBackground = wintypes.HBRUSH(6)
    wc.lpszClassName = class_name
    user32.RegisterClassExW(ctypes.byref(wc))

    hwnd = user32.CreateWindowExW(
        0, class_name, args.title, WS_OVERLAPPEDWINDOW,
        120, 100, 660, 520, None, None, hinstance, None,
    )
    if not hwnd:
        raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
    hwnd_box.value = hwnd

    def child(name: str, control_id: int, class_name_child: str, text: str, style: int, x: int, y: int, width: int, height: int) -> int:
        control = user32.CreateWindowExW(
            0, class_name_child, text, style | WS_CHILD | WS_VISIBLE,
            x, y, width, height, hwnd, wintypes.HMENU(control_id), hinstance, None,
        )
        if not control:
            raise OSError(ctypes.get_last_error(), f"could not create {name}")
        controls[name] = control
        return control

    child("label_name", 1100, "STATIC", "Name", 0, 24, 20, 560, 22)
    child("name_edit", 1101, "EDIT", "initial name", WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL, 24, 44, 580, 28)
    child("label_password", 1102, "STATIC", "API key", 0, 24, 86, 560, 22)
    child("password_edit", 1103, "EDIT", "fixture-secret-123", WS_BORDER | WS_TABSTOP | ES_PASSWORD | ES_AUTOHSCROLL, 24, 110, 580, 28)
    child("enable_check", 1104, "BUTTON", "Enable feature", WS_TABSTOP | BS_AUTOCHECKBOX, 24, 152, 240, 28)
    child("save_button", 1001, "BUTTON", "Save", WS_TABSTOP, 24, 196, 130, 34)
    child("noop_button", 1004, "BUTTON", "Do nothing", WS_TABSTOP, 166, 196, 130, 34)
    child("delayed_button", 1005, "BUTTON", "Delayed save", WS_TABSTOP, 308, 196, 150, 34)
    child("reset_button", 1006, "BUTTON", "Reset", WS_TABSTOP, 470, 196, 130, 34)
    child("status_label", 1105, "STATIC", "Ready", 0, 24, 258, 560, 28)
    child("notes_edit", 1106, "EDIT", "line one\r\nline two", WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL, 24, 306, 580, 100)
    user32.SetTimer(hwnd, TIMEOUT_TIMER, int(args.timeout * 1000), None)
    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    user32.UpdateWindow(hwnd)

    client = wintypes.RECT()
    outer = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(client))
    user32.GetWindowRect(hwnd, ctypes.byref(outer))
    payload = {
        "hwnd": int(hwnd),
        "pid": __import__("os").getpid(),
        "title": args.title,
        "controls": {k: int(v) for k, v in controls.items()},
        "client": [client.right - client.left, client.bottom - client.top],
        "window_rect": [outer.left, outer.top, outer.right, outer.bottom],
    }
    print("READY " + json.dumps(payload), flush=True)

    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


def _run_tk(timeout: float, title: str) -> int:
    import tkinter as tk

    root = tk.Tk()
    root.title(title)
    root.geometry("620x420+140+120")
    state = {"status": "Ready", "count": 0}
    tk.Label(root, text="Name").pack(anchor="w", padx=20, pady=(20, 2))
    tk.Entry(root).pack(fill="x", padx=20)
    tk.Button(root, text="Save", command=lambda: (state.update(status="Saved"), root.update())).pack(anchor="w", padx=20, pady=8)
    tk.Label(root, textvariable=tk.StringVar(value=state["status"])).pack(anchor="w", padx=20)
    root.update()
    hwnd = int(ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id())
    print("READY " + json.dumps({"hwnd": hwnd, "pid": __import__("os").getpid(), "title": title, "accessibility": "tk"}), flush=True)
    root.after(int(timeout * 1000), root.destroy)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
