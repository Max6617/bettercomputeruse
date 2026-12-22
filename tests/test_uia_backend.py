"""Checks for the Windows UI Automation backend against the Win32 fixture."""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

import pytest
import win32gui

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bettercomputeruse.domain import DispatchOutcome, Rect, UiaNode, UiaRead
from bettercomputeruse.uia import UIAEngine, choose_press_pattern, derive_press_state

FIXTURE = ROOT / "tests" / "fixtures" / "win32_window.py"
TITLE = "Better Computer Use Fixture"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_ssize_t]
_user32.SendMessageW.restype = ctypes.c_ssize_t


def _native_text(hwnd: int) -> str:
    # GetWindowText returns the stale caption for a cross-process EDIT; WM_GETTEXT does not.
    length = int(_user32.SendMessageW(wintypes.HWND(hwnd), 0x000E, 0, 0))
    buffer = ctypes.create_unicode_buffer(length + 2)
    _user32.SendMessageW(wintypes.HWND(hwnd), 0x000D, length + 1, ctypes.addressof(buffer))
    return buffer.value


def _make_node(
    control_type: int,
    role: str,
    patterns: tuple[str, ...] = (),
    *,
    toggle_state: int | None = None,
    selected: bool | None = None,
    expand_state: int | None = None,
    value_readonly: bool | None = None,
    password: bool = False,
) -> UiaNode:
    return UiaNode(
        runtime_id=(1, 2),
        control_type=control_type,
        role=role,
        name="node",
        automation_id="",
        class_name="",
        rect=Rect(0, 0, 20, 20),
        enabled=True,
        offscreen=False,
        focusable=True,
        focused=False,
        password=password,
        value=None,
        patterns=patterns,
        toggle_state=toggle_state,
        selected=selected,
        expand_state=expand_state,
        value_readonly=value_readonly,
    )


def _find(read, *, role: str | None = None, name: str | None = None, automation_id: str | None = None) -> UiaNode:
    found = [
        node
        for node in read.nodes
        if (role is None or node.role == role)
        and (name is None or node.name == name)
        and (automation_id is None or node.automation_id == automation_id)
    ]
    assert len(found) == 1, [(node.role, node.name, node.automation_id) for node in found]
    return found[0]


@pytest.fixture
def native():
    proc = subprocess.Popen(
        [sys.executable, str(FIXTURE), "--timeout", "60"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=CREATE_NO_WINDOW,
    )
    try:
        line = proc.stdout.readline().strip()
        assert line.startswith("READY "), f"fixture did not start: {line!r}"
        info = json.loads(line[len("READY ") :])
        engine = UIAEngine()
    except BaseException:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        raise
    try:
        yield info, engine, proc
    finally:
        engine.close()
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            stream.close()


def test_choose_press_pattern_priority():
    checkbox = _make_node(50002, "CheckBox", ("invoke", "toggle"), toggle_state=0)
    assert choose_press_pattern(checkbox) == "toggle"
    assert UIAEngine.choose_press_pattern(checkbox) == "toggle"
    assert UIAEngine.derive_press_state(checkbox, "toggle") == ("checked", True)
    assert choose_press_pattern(_make_node(50002, "CheckBox", ("invoke",))) == "invoke"
    toggle_button = _make_node(50000, "Button", ("invoke", "toggle"), toggle_state=0)
    assert choose_press_pattern(toggle_button) == "toggle"
    radio = _make_node(50013, "RadioButton", ("select", "invoke"), selected=False)
    assert choose_press_pattern(radio) == "select"
    for control_type, role in ((50007, "ListItem"), (50011, "MenuItem"), (50019, "TabItem"), (50024, "TreeItem")):
        node = _make_node(control_type, role, ("select", "invoke"), selected=False)
        assert choose_press_pattern(node) == "select"
    tree = _make_node(50024, "TreeItem", ("select", "expand", "invoke"), selected=False, expand_state=0)
    assert choose_press_pattern(tree) == "select"
    combo = _make_node(50003, "ComboBox", ("expand", "invoke"), expand_state=0)
    assert choose_press_pattern(combo) == "expand"
    assert choose_press_pattern(_make_node(50003, "ComboBox", ("expand", "invoke"), expand_state=2)) == "expand"
    assert choose_press_pattern(_make_node(50003, "ComboBox", ("expand", "invoke"), expand_state=1)) == "collapse"
    assert choose_press_pattern(_make_node(50003, "ComboBox", ("expand", "invoke"), expand_state=3)) == "invoke"
    assert choose_press_pattern(_make_node(50000, "Button", ("invoke",))) == "invoke"
    assert choose_press_pattern(_make_node(50020, "Text", ())) is None
    assert choose_press_pattern(_make_node(50004, "Edit", ("value",))) is None


def test_derive_press_state():
    checkbox = _make_node(50002, "CheckBox", ("invoke", "toggle"), toggle_state=0)
    assert derive_press_state(checkbox, "toggle") == ("checked", True)
    assert derive_press_state(_make_node(50002, "CheckBox", ("toggle",), toggle_state=1), "toggle") == ("checked", False)
    assert derive_press_state(_make_node(50002, "CheckBox", ("toggle",), toggle_state=2), "toggle") is None
    assert derive_press_state(_make_node(50002, "CheckBox", ("invoke",), toggle_state=0), "toggle") is None
    radio = _make_node(50013, "RadioButton", ("select",), selected=False)
    assert derive_press_state(radio, "select") == ("selected", True)
    combo = _make_node(50003, "ComboBox", ("expand",), expand_state=0)
    assert derive_press_state(combo, "expand") == ("expanded", True)
    assert derive_press_state(_make_node(50003, "ComboBox", ("expand",), expand_state=1), "collapse") == ("expanded", False)
    assert derive_press_state(_make_node(50003, "ComboBox", ("expand",), expand_state=3), "expand") is None
    button = _make_node(50000, "Button", ("invoke",))
    assert derive_press_state(button, "invoke") is None
    assert derive_press_state(button, "bogus") is None


def test_engine_uses_one_dedicated_worker_thread():
    import threading

    engine = UIAEngine()
    seen: list[int] = []

    def collect(hwnd: int, max_nodes: int, max_depth: int):
        seen.append(threading.get_ident())
        return UiaRead((), True), []

    engine._collect = collect
    try:
        engine.read_window(1)
        engine.read_window(2)
        assert engine.dispatch(3, (1, 2), "press") == DispatchOutcome(False, "", error="STALE_TARGET")
    finally:
        engine.close()
    assert len(seen) == 3
    assert len(set(seen)) == 1
    assert seen[0] != threading.get_ident()
    assert engine.read_window(1).complete is False
    engine.close()


def test_dispatch_reports_uncertain_when_pattern_call_raises():
    engine = UIAEngine()
    node = _make_node(50000, "Button", ("invoke",))
    calls: list[str] = []

    class FailingInvoke:
        def Invoke(self) -> None:
            calls.append("Invoke")
            raise RuntimeError("provider exploded")

    engine._collect = lambda hwnd, max_nodes, max_depth: (UiaRead((node,), True), [object()])
    engine._quiet_cached_pattern = lambda element, pattern: FailingInvoke()
    try:
        outcome = engine.dispatch(4242, node.runtime_id, "press")
    finally:
        engine.close()
    assert outcome == DispatchOutcome(
        True, "InvokePattern", error="RuntimeError: provider exploded", uncertain=True
    )
    assert calls == ["Invoke"]

    editable = _make_node(50004, "Edit", ("value",), value_readonly=False)

    class FailingSetValue:
        def SetValue(self, value: str) -> None:
            calls.append(f"SetValue:{value}")
            raise RuntimeError("write rejected")

    engine = UIAEngine()
    engine._collect = lambda hwnd, max_nodes, max_depth: (UiaRead((editable,), True), [object()])
    engine._quiet_cached_pattern = lambda element, pattern: FailingSetValue()
    try:
        outcome = engine.dispatch(4242, editable.runtime_id, "set", text="new")
    finally:
        engine.close()
    assert outcome == DispatchOutcome(True, "ValuePattern", error="RuntimeError: write rejected", uncertain=True)
    assert calls == ["Invoke", "SetValue:new"]


@pytest.mark.live
def test_live_read_window(native):
    info, engine, _proc = native
    hwnd = int(info["hwnd"])
    read = engine.read_window(hwnd)
    assert read.complete is True
    assert read.error is None
    assert read.unreadable == 0
    assert read.root_name == TITLE
    assert read.nodes
    assert read.nodes[0].role == "Window"
    assert read.nodes[0].name == TITLE
    assert all(node.control_type != 50037 for node in read.nodes)
    assert all(node.role != "TitleBar" for node in read.nodes)
    assert all(node.rect.area > 0 for node in read.nodes)
    assert all(node.offscreen is False for node in read.nodes)

    name_edit = _find(read, role="Edit", name="Name")
    assert name_edit.value == "initial name"
    assert name_edit.password is False
    assert name_edit.value_readonly is False
    assert "value" in name_edit.patterns
    assert name_edit.enabled is True
    assert name_edit.focusable is True
    assert name_edit.focused is False
    native_rect = win32gui.GetWindowRect(int(info["controls"]["name_edit"]))
    assert (
        name_edit.rect.x,
        name_edit.rect.y,
        name_edit.rect.x + name_edit.rect.w,
        name_edit.rect.y + name_edit.rect.h,
    ) == native_rect

    checkbox = _find(read, role="CheckBox", name="Enable feature")
    assert checkbox.patterns == ("invoke", "toggle")
    assert checkbox.toggle_state == 0
    assert checkbox.value is None
    assert choose_press_pattern(checkbox) == "toggle"
    assert derive_press_state(checkbox, "toggle") == ("checked", True)

    save = _find(read, role="Button", name="Save")
    assert save.patterns == ("invoke",)
    assert choose_press_pattern(save) == "invoke"

    password = _find(read, role="Edit", name="API key")
    assert password.password is True
    assert password.automation_id == "1103"
    assert password.value is None

    status = _find(read, role="Text", automation_id="1105")
    assert status.name == "Ready"
    assert status.patterns == ()

    again = engine.read_window(hwnd)
    assert [node.runtime_id for node in again.nodes] == [node.runtime_id for node in read.nodes]
    assert [node.rect for node in again.nodes] == [node.rect for node in read.nodes]


@pytest.mark.live
def test_live_value_set_and_password_refusal(native):
    info, engine, _proc = native
    hwnd = int(info["hwnd"])
    read = engine.read_window(hwnd)
    edit = _find(read, role="Edit", name="Name")
    password = _find(read, role="Edit", name="API key")

    assert engine.dispatch(hwnd, edit.runtime_id, "set", text="changed by engine") == DispatchOutcome(
        True, "ValuePattern"
    )
    fresh = engine.read_window(hwnd)
    assert _find(fresh, role="Edit", name="Name").value == "changed by engine"
    assert _native_text(int(info["controls"]["name_edit"])) == "changed by engine"
    assert _find(fresh, role="Edit", name="API key").value is None

    assert engine.dispatch(hwnd, password.runtime_id, "set", text="should not be written") == DispatchOutcome(
        False, "", error="NO_PATTERN"
    )
    label = _find(fresh, role="Text", automation_id="1105")
    assert engine.dispatch(hwnd, label.runtime_id, "press") == DispatchOutcome(False, "", error="NO_PATTERN")
    after = _find(engine.read_window(hwnd), role="Edit", name="API key")
    assert after.password is True
    assert after.value is None


@pytest.mark.live
def test_live_toggle_press_flips_checkbox(native):
    info, engine, _proc = native
    hwnd = int(info["hwnd"])
    before = _find(engine.read_window(hwnd), role="CheckBox", name="Enable feature")
    assert before.toggle_state == 0
    assert engine.dispatch(hwnd, before.runtime_id, "press") == DispatchOutcome(True, "TogglePattern")
    after = _find(engine.read_window(hwnd), role="CheckBox", name="Enable feature")
    assert after.toggle_state == 1
    assert after.runtime_id == before.runtime_id
    assert derive_press_state(after, "toggle") == ("checked", False)
    assert engine.dispatch(hwnd, after.runtime_id, "press") == DispatchOutcome(True, "TogglePattern")
    assert _find(engine.read_window(hwnd), role="CheckBox", name="Enable feature").toggle_state == 0


@pytest.mark.live
def test_live_supplied_press_pattern_overrides_choice(native):
    info, engine, _proc = native
    hwnd = int(info["hwnd"])
    read = engine.read_window(hwnd)
    checkbox = _find(read, role="CheckBox", name="Enable feature")
    assert choose_press_pattern(checkbox) == "toggle"
    outcome = engine.dispatch(hwnd, checkbox.runtime_id, "press", press_pattern="invoke")
    assert outcome == DispatchOutcome(True, "InvokePattern")
    assert _find(engine.read_window(hwnd), role="CheckBox", name="Enable feature").toggle_state == 1
    save = _find(read, role="Button", name="Save")
    assert engine.dispatch(hwnd, save.runtime_id, "press", press_pattern="toggle") == DispatchOutcome(
        False, "", error="NO_PATTERN"
    )
    assert engine.dispatch(hwnd, save.runtime_id, "press", press_pattern="bogus") == DispatchOutcome(
        False, "", error="NO_PATTERN"
    )


@pytest.mark.live
def test_live_invoke_save_and_inert_button(native):
    info, engine, _proc = native
    hwnd = int(info["hwnd"])
    read = engine.read_window(hwnd)
    save = _find(read, role="Button", name="Save")
    noop = _find(read, role="Button", name="Do nothing")
    assert choose_press_pattern(noop) == "invoke"
    assert engine.dispatch(hwnd, save.runtime_id, "press") == DispatchOutcome(True, "InvokePattern")
    assert _find(engine.read_window(hwnd), role="Text", automation_id="1105").name == "Saved"
    outcome = engine.dispatch(hwnd, noop.runtime_id, "press")
    assert outcome == DispatchOutcome(True, "InvokePattern")
    time.sleep(0.05)
    assert _find(engine.read_window(hwnd), role="Text", automation_id="1105").name == "Saved"


@pytest.mark.live
def test_live_read_limits_report_incomplete(native):
    info, engine, _proc = native
    hwnd = int(info["hwnd"])
    full = engine.read_window(hwnd)
    limited = engine.read_window(hwnd, max_nodes=2)
    assert len(limited.nodes) == 2
    assert limited.complete is False
    assert limited.error
    assert limited.unreadable == 0
    shallow = engine.read_window(hwnd, max_depth=0)
    assert len(shallow.nodes) == 1
    assert shallow.nodes[0].role == "Window"
    assert shallow.complete is False
    assert shallow.error
    assert len(limited.nodes) < len(full.nodes)
    assert engine.read_window(hwnd, max_nodes=0).nodes == ()


@pytest.mark.live
def test_live_stale_target_and_vanished_window(native):
    info, engine, proc = native
    hwnd = int(info["hwnd"])
    read = engine.read_window(hwnd)
    edit = _find(read, role="Edit", name="Name")
    stale = engine.dispatch(hwnd, (42, 999_999_999), "press")
    assert stale == DispatchOutcome(False, "", error="STALE_TARGET")
    assert engine.dispatch(hwnd, edit.runtime_id, "dance") == DispatchOutcome(False, "", error="UNKNOWN_ACTION")

    proc.terminate()
    proc.wait(timeout=5)
    gone = engine.read_window(hwnd)
    assert gone.nodes == ()
    assert gone.complete is False
    assert gone.error
    outcome = engine.dispatch(hwnd, edit.runtime_id, "press")
    assert outcome == DispatchOutcome(False, "", error="STALE_TARGET")
    assert engine.read_window(0).error

    engine.close()
    assert engine.read_window(hwnd).complete is False
    assert engine.read_window(hwnd).error
    engine.close()
