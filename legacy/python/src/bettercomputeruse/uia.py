"""Windows UI Automation backend.

One ``UIAEngine`` owns one dedicated COM worker thread. Every COM call, from
tree reads to pattern dispatch, runs on that thread; callers only ever receive
plain domain records.
"""

from __future__ import annotations

import ctypes
import gc
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import comtypes
import comtypes.client

from .domain import DispatchOutcome, Rect, UiaNode, UiaRead

__all__ = ["UIAEngine", "choose_press_pattern", "derive_press_state"]


_TITLE_BAR = 50037
_CHECK_BOX = 50002

_CONTROL_TYPES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

_PROP_RUNTIME_ID = 30000
_PROP_BOUNDING_RECT = 30001
_PROP_CONTROL_TYPE = 30003
_PROP_NAME = 30005
_PROP_FOCUSED = 30008
_PROP_FOCUSABLE = 30009
_PROP_ENABLED = 30010
_PROP_AUTOMATION_ID = 30011
_PROP_CLASS_NAME = 30012
_PROP_PASSWORD = 30019
_PROP_OFFSCREEN = 30022
_PROP_VALUE = 30045
_PROP_VALUE_READONLY = 30046
_PROP_EXPAND_STATE = 30070
_PROP_SELECTED = 30079
_PROP_TOGGLE_STATE = 30086

_CACHED_PROPERTIES = (
    _PROP_RUNTIME_ID,
    _PROP_BOUNDING_RECT,
    _PROP_CONTROL_TYPE,
    _PROP_NAME,
    _PROP_FOCUSED,
    _PROP_FOCUSABLE,
    _PROP_ENABLED,
    _PROP_AUTOMATION_ID,
    _PROP_CLASS_NAME,
    _PROP_PASSWORD,
    _PROP_OFFSCREEN,
    _PROP_VALUE,
    _PROP_VALUE_READONLY,
    _PROP_EXPAND_STATE,
    _PROP_SELECTED,
    _PROP_TOGGLE_STATE,
)

# (normalized name, UIA pattern id, comtypes interface class name)
_PATTERNS: tuple[tuple[str, int, str], ...] = (
    ("invoke", 10000, "IUIAutomationInvokePattern"),
    ("toggle", 10015, "IUIAutomationTogglePattern"),
    ("select", 10010, "IUIAutomationSelectionItemPattern"),
    ("expand", 10005, "IUIAutomationExpandCollapsePattern"),
    ("value", 10002, "IUIAutomationValuePattern"),
)
_PATTERN_NAMES = tuple(name for name, _, _ in _PATTERNS)
_PATTERN_BY_NAME = {name: (pattern_id, interface) for name, pattern_id, interface in _PATTERNS}

_PRESS_METHODS = {
    "invoke": "Invoke",
    "toggle": "Toggle",
    "select": "Select",
    "expand": "Expand",
    "collapse": "Collapse",
}
_PRESS_VIA = {
    "invoke": "InvokePattern",
    "toggle": "TogglePattern",
    "select": "SelectionItemSelect",
    "expand": "ExpandCollapseExpand",
    "collapse": "ExpandCollapseCollapse",
}
_PRESS_PATTERN = {
    "invoke": "invoke",
    "toggle": "toggle",
    "select": "select",
    "expand": "expand",
    "collapse": "expand",
}
_VALUE_VIA = "ValuePattern"

_SELECTION_CONTROL_TYPES = frozenset({50007, 50011, 50013, 50019, 50024})
_SELECTION_ROLES = frozenset({"listitem", "menuitem", "radiobutton", "tabitem", "treeitem"})

_MISSING = object()


def _describe(exc: BaseException) -> str:
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    return bool(value)


def _opt_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _opt_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _runtime_id(value: Any) -> tuple[int, ...]:
    if value is None:
        return ()
    if isinstance(value, int):
        return (value,)
    try:
        return tuple(int(part) for part in value)
    except (TypeError, ValueError):
        return ()


def _rect(value: Any) -> Rect | None:
    """Normalize comtypes' (x, y, width, height) tuple or a RECT-like object."""
    if value is None:
        return None
    try:
        if hasattr(value, "left") and hasattr(value, "right"):
            left = float(value.left)
            top = float(value.top)
            width = float(value.right) - left
            height = float(value.bottom) - top
        else:
            parts = tuple(value)
            if len(parts) != 4:
                return None
            left, top, width, height = (float(part) for part in parts)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(number) for number in (left, top, width, height)):
        return None
    return Rect(int(round(left)), int(round(top)), int(round(width)), int(round(height)))


def _window_alive(hwnd: int) -> bool:
    try:
        return bool(ctypes.windll.user32.IsWindow(ctypes.c_void_p(hwnd)))
    except Exception:
        return False


def _normalized_role(role: str) -> str:
    return role.strip().lower().replace(" ", "")


def _is_selection_item(node: UiaNode) -> bool:
    return node.control_type in _SELECTION_CONTROL_TYPES or _normalized_role(node.role) in _SELECTION_ROLES


def _is_checkbox_like(node: UiaNode) -> bool:
    if node.control_type == _CHECK_BOX or _normalized_role(node.role) == "checkbox":
        return True
    if node.toggle_state is None:
        return False
    # Toggle-capable buttons and custom controls behave like checkboxes. Items
    # that can select or expand keep the priority the brief gives those actions.
    if _is_selection_item(node) and ("select" in node.patterns or "expand" in node.patterns):
        return False
    return True


def choose_press_pattern(node: UiaNode) -> str | None:
    """Choose one press route for a node; ``None`` when no route applies."""
    patterns = node.patterns
    if "toggle" in patterns and _is_checkbox_like(node):
        return "toggle"
    if "select" in patterns and _is_selection_item(node):
        return "select"
    if "expand" in patterns:
        if node.expand_state in (0, 2):
            return "expand"
        if node.expand_state == 1:
            return "collapse"
    if "invoke" in patterns:
        return "invoke"
    return None


def derive_press_state(node: UiaNode, pattern: str) -> tuple[str, bool] | None:
    """Expected observable state after ``pattern`` is pressed, if any."""
    if pattern == "toggle":
        if "toggle" not in node.patterns or node.toggle_state not in (0, 1):
            return None
        return ("checked", node.toggle_state == 0)
    if pattern == "select":
        if "select" not in node.patterns:
            return None
        return ("selected", True)
    if pattern in ("expand", "collapse"):
        if "expand" not in node.patterns or node.expand_state is None or node.expand_state == 3:
            return None
        return ("expanded", pattern == "expand")
    return None


class _ClosedError(RuntimeError):
    pass


class UIAEngine:
    """Synchronous facade over one COM worker thread."""

    choose_press_pattern = staticmethod(choose_press_pattern)
    derive_press_state = staticmethod(derive_press_state)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._init_error: str | None = None
        self._com_initialized = False
        self._mod: Any = None
        self._uia: Any = None
        self._request: Any = None
        self._walker: Any = None
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="uia-engine",
            initializer=self._init_worker,
        )

    def __enter__(self) -> "UIAEngine":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------ worker

    def _init_worker(self) -> None:
        try:
            comtypes.CoInitialize()
            self._com_initialized = True
            try:
                # UIA reports physical pixels only when the process is DPI aware.
                user32 = ctypes.windll.user32
                user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except Exception:
                pass  # Awareness was already fixed by the host process.
            try:
                ctypes.windll.user32.IsWindow.argtypes = [ctypes.c_void_p]
                ctypes.windll.user32.IsWindow.restype = ctypes.c_int
            except Exception:
                pass
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.CoCreateInstance(
                mod.CUIAutomation._reg_clsid_,
                interface=mod.IUIAutomation,
                clsctx=comtypes.CLSCTX_INPROC_SERVER,
            )
            request = uia.CreateCacheRequest()
            request.TreeScope = mod.TreeScope_Element
            request.AutomationElementMode = mod.AutomationElementMode_Full
            for property_id in _CACHED_PROPERTIES:
                request.AddProperty(property_id)
            for _, pattern_id, _ in _PATTERNS:
                request.AddPattern(pattern_id)
            walker = uia.ControlViewWalker
            self._mod = mod
            self._uia = uia
            self._request = request
            self._walker = walker
        except Exception as exc:
            self._init_error = _describe(exc)

    def _teardown_worker(self) -> None:
        self._walker = None
        self._request = None
        self._uia = None
        self._mod = None
        gc.collect()
        if self._com_initialized:
            self._com_initialized = False
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass

    def _submit(self, fn: Any, *args: Any) -> Any:
        with self._lock:
            if self._closed:
                raise _ClosedError("UIAEngine is closed")
            return self._executor.submit(self._run_task, fn, *args)

    def _run_task(self, fn: Any, *args: Any) -> Any:
        if self._init_error is not None:
            raise RuntimeError(f"UI Automation worker failed to start: {self._init_error}")
        return fn(*args)

    def close(self) -> None:
        """Stop the worker thread after releasing its COM objects."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        executor = self._executor
        try:
            executor.submit(self._teardown_worker).result(timeout=2.0)
        except Exception:
            pass
        # Never block server shutdown on a dead or hung provider thread.
        executor.shutdown(wait=False, cancel_futures=True)

    # --------------------------------------------------------------- public API

    def read_window(self, hwnd: int, max_nodes: int = 600, max_depth: int = 25) -> UiaRead:
        try:
            future = self._submit(self._read_worker, int(hwnd), int(max_nodes), int(max_depth))
        except _ClosedError as exc:
            return UiaRead((), False, error=str(exc))
        except Exception as exc:
            return UiaRead((), False, error=_describe(exc))
        try:
            return future.result(timeout=5.0)
        except TimeoutError:
            return UiaRead((), False, error="UI Automation read timed out")
        except Exception as exc:
            return UiaRead((), False, error=_describe(exc))

    def dispatch(
        self,
        hwnd: int,
        runtime_id: tuple[int, ...],
        action: str,
        *,
        text: str | None = None,
        press_pattern: str | None = None,
        expected_role: str | None = None,
        expected_name: str | None = None,
        expected_automation_id: str | None = None,
        expected_enabled: bool | None = None,
    ) -> DispatchOutcome:
        try:
            future = self._submit(
                self._dispatch_worker, int(hwnd), runtime_id, action, text, press_pattern,
                expected_role, expected_name, expected_automation_id, expected_enabled,
            )
        except _ClosedError as exc:
            return DispatchOutcome(False, "", error=str(exc))
        except Exception as exc:
            return DispatchOutcome(False, "", error=_describe(exc))
        try:
            return future.result(timeout=10.0)
        except TimeoutError:
            return DispatchOutcome(True, "", error="UI Automation did not return in time; the input route may still be in flight", uncertain=True)
        except Exception as exc:
            return DispatchOutcome(False, "", error=_describe(exc))

    # ------------------------------------------------------------- worker logic

    def _read_worker(self, hwnd: int, max_nodes: int, max_depth: int) -> UiaRead:
        read, _elements = self._collect(hwnd, max_nodes, max_depth)
        return read

    def _dispatch_worker(
        self,
        hwnd: int,
        runtime_id: Any,
        action: str,
        text: str | None,
        press_pattern: str | None,
        expected_role: str | None = None,
        expected_name: str | None = None,
        expected_automation_id: str | None = None,
        expected_enabled: bool | None = None,
    ) -> DispatchOutcome:
        try:
            target = tuple(int(part) for part in runtime_id)
        except Exception:
            return DispatchOutcome(False, "", error="STALE_TARGET")

        read, elements = self._collect(hwnd, 600, 25)
        def matches(node: Any) -> bool:
            if node.runtime_id != target:
                return False
            if expected_role is not None and node.role != expected_role:
                return False
            if expected_name is not None and node.name != expected_name:
                return False
            if expected_automation_id is not None and node.automation_id != expected_automation_id:
                return False
            if expected_enabled is not None and bool(node.enabled) != bool(expected_enabled):
                return False
            return True

        index = next((i for i, node in enumerate(read.nodes) if matches(node)), None)
        if index is None:
            return DispatchOutcome(False, "", error="STALE_TARGET")
        node = read.nodes[index]
        element = elements[index]

        if action == "set":
            if node.password or "value" not in node.patterns or node.value_readonly is not False:
                return DispatchOutcome(False, "", error="NO_PATTERN")
            pointer = self._quiet_cached_pattern(element, "value")
            if pointer is None:
                return DispatchOutcome(False, "", error="NO_PATTERN")
            try:
                pointer.SetValue("" if text is None else str(text))
            except Exception as exc:
                return DispatchOutcome(True, _VALUE_VIA, error=_describe(exc), uncertain=True)
            return DispatchOutcome(True, _VALUE_VIA)

        if action != "press":
            return DispatchOutcome(False, "", error="UNKNOWN_ACTION")

        if press_pattern is not None:
            pattern = press_pattern.strip().lower() if isinstance(press_pattern, str) else ""
            if pattern not in _PRESS_METHODS:
                return DispatchOutcome(False, "", error="NO_PATTERN")
        else:
            chosen = choose_press_pattern(node)
            if chosen is None:
                return DispatchOutcome(False, "", error="NO_PATTERN")
            pattern = chosen

        if _PRESS_PATTERN[pattern] not in node.patterns:
            return DispatchOutcome(False, "", error="NO_PATTERN")
        pointer = self._quiet_cached_pattern(element, _PRESS_PATTERN[pattern])
        if pointer is None:
            return DispatchOutcome(False, "", error="NO_PATTERN")

        via = _PRESS_VIA[pattern]
        try:
            getattr(pointer, _PRESS_METHODS[pattern])()
        except Exception as exc:
            return DispatchOutcome(True, via, error=_describe(exc), uncertain=True)
        return DispatchOutcome(True, via)

    def _cached_pattern(self, element: Any, pattern: str) -> Any:
        pattern_id, interface_name = _PATTERN_BY_NAME[pattern]
        interface = getattr(self._mod, interface_name)
        pointer = element.GetCachedPatternAs(pattern_id, interface._iid_)
        if not pointer:
            return None
        return comtypes.cast(pointer, comtypes.POINTER(interface))

    def _quiet_cached_pattern(self, element: Any, pattern: str) -> Any:
        try:
            return self._cached_pattern(element, pattern)
        except Exception:
            return None

    def _has_pattern(self, element: Any, pattern: str) -> bool:
        return self._quiet_cached_pattern(element, pattern) is not None

    def _collect(self, hwnd: int, max_nodes: int, max_depth: int) -> tuple[UiaRead, list[Any]]:
        """Traverse the ControlView with cached reads; worker thread only."""
        if not _window_alive(hwnd):
            return UiaRead((), False, error="window unavailable: hwnd is not a live window"), []
        try:
            root = self._uia.ElementFromHandleBuildCache(hwnd, self._request)
        except Exception as exc:
            return UiaRead((), False, error=f"window unavailable: {_describe(exc)}"), []
        if not root:
            return UiaRead((), False, error="window unavailable: no UI Automation element for hwnd"), []

        nodes: list[UiaNode] = []
        elements: list[Any] = []
        scanned = 0
        unreadable = 0
        node_limit_hit = False
        depth_limit_hit = False
        stop = False
        root_name = ""

        def visit(element: Any, depth: int) -> None:
            nonlocal scanned, unreadable, node_limit_hit, depth_limit_hit, stop, root_name
            if stop:
                return
            scanned += 1
            try:
                control_type = _opt_int(element.GetCachedPropertyValue(_PROP_CONTROL_TYPE))
                offscreen = bool(element.GetCachedPropertyValue(_PROP_OFFSCREEN))
                rect = _rect(element.GetCachedPropertyValue(_PROP_BOUNDING_RECT))
            except Exception:
                unreadable += 1
                return
            if control_type == _TITLE_BAR:
                return
            if offscreen or rect is None or rect.area <= 0:
                return
            if depth > max_depth:
                depth_limit_hit = True
                stop = True
                return
            if len(nodes) >= max_nodes:
                node_limit_hit = True
                stop = True
                return

            failed = False

            def prop(property_id: int, default: Any = None) -> Any:
                nonlocal failed
                try:
                    return element.GetCachedPropertyValue(property_id)
                except Exception:
                    failed = True
                    return default

            runtime_id = _runtime_id(prop(_PROP_RUNTIME_ID))
            name = _text(prop(_PROP_NAME))
            automation_id = _text(prop(_PROP_AUTOMATION_ID))
            class_name = _text(prop(_PROP_CLASS_NAME))
            enabled = _bool(prop(_PROP_ENABLED), False)
            focused = _bool(prop(_PROP_FOCUSED), False)
            focusable = _bool(prop(_PROP_FOCUSABLE), False)
            # An unreadable password flag is treated conservatively as a secret.
            password = _bool(prop(_PROP_PASSWORD, True), True)

            patterns = tuple(pattern for pattern in _PATTERN_NAMES if self._has_pattern(element, pattern))

            toggle_state: int | None = None
            selected: bool | None = None
            expand_state: int | None = None
            value_readonly: bool | None = None
            value: str | None = None

            if "toggle" in patterns:
                toggle_state = _opt_int(prop(_PROP_TOGGLE_STATE))
            if "select" in patterns:
                selected = _opt_bool(prop(_PROP_SELECTED))
            if "expand" in patterns:
                expand_state = _opt_int(prop(_PROP_EXPAND_STATE))
            if "value" in patterns:
                value_readonly = _opt_bool(prop(_PROP_VALUE_READONLY))
                if not password:
                    raw_value = prop(_PROP_VALUE, _MISSING)
                    value = None if raw_value is _MISSING else _text(raw_value)

            if failed:
                unreadable += 1
            if runtime_id:
                nodes.append(
                    UiaNode(
                        runtime_id=runtime_id,
                        control_type=control_type if control_type is not None else 0,
                        role=_CONTROL_TYPES.get(control_type, "Unknown"),
                        name=name,
                        automation_id=automation_id,
                        class_name=class_name,
                        rect=rect,
                        enabled=enabled,
                        offscreen=False,
                        focusable=focusable,
                        focused=focused,
                        password=password,
                        value=value,
                        patterns=patterns,
                        toggle_state=toggle_state,
                        selected=selected,
                        expand_state=expand_state,
                        value_readonly=value_readonly,
                    )
                )
                elements.append(element)
                if depth == 0:
                    root_name = name
            elif not failed:
                unreadable += 1

            try:
                child = self._walker.GetFirstChildElementBuildCache(element, self._request)
            except Exception:
                unreadable += 1
                return
            while child and not stop:
                visit(child, depth + 1)
                if stop:
                    break
                try:
                    child = self._walker.GetNextSiblingElementBuildCache(child, self._request)
                except Exception:
                    unreadable += 1
                    break

        failure_suffix = ""
        try:
            visit(root, 0)
        except Exception as exc:
            unreadable += 1
            failure_suffix = f"traversal aborted: {_describe(exc)}"

        if not _window_alive(hwnd):
            # ElementFromHandle can hand back a dead or offscreen element after
            # the window is destroyed; a complete empty read would hide that.
            return UiaRead((), False, error="window unavailable: window vanished during read"), []

        reasons: list[str] = []
        if node_limit_hit:
            reasons.append(f"truncated: node limit {max_nodes} reached")
        if depth_limit_hit:
            reasons.append(f"truncated: depth limit {max_depth} reached")
        if unreadable:
            reasons.append(f"{unreadable} unreadable element(s)")
        if failure_suffix:
            reasons.append(failure_suffix)
        error = "; ".join(reasons)
        complete = not reasons
        read = UiaRead(
            nodes=tuple(nodes),
            complete=complete,
            unreadable=unreadable,
            scanned=scanned,
            root_name=root_name,
            error=error or None,
        )
        return read, elements
