"""Fake-desktop regressions for red-team fixes in the engine and policy."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bettercomputeruse import capture, engine as engine_mod, policy, win32
from bettercomputeruse.domain import (
    DispatchOutcome,
    HarnessError,
    Node,
    Rect,
    UiaNode,
    UiaRead,
    WindowInfo,
)
from bettercomputeruse.engine import Engine
from bettercomputeruse.policy import (
    Watchdog,
    evaluate_claims,
    node_wire,
    normalize_expect,
    state_signature,
)


PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
WINDOW = WindowInfo(
    hwnd=101,
    pid=202,
    process="fake.exe",
    title="Fake fixture",
    rect=Rect(10, 20, 64, 48),
    foreground=False,
    minimized=False,
    elevated=False,
)


def _uia_node(
    runtime_id: tuple[int, ...],
    role: str,
    name: str,
    *,
    patterns: tuple[str, ...] = (),
    value: str | None = None,
    toggle_state: int | None = None,
    value_readonly: bool | None = None,
) -> UiaNode:
    return UiaNode(
        runtime_id=runtime_id,
        control_type=50000,
        role=role,
        name=name,
        automation_id="",
        class_name="",
        rect=Rect(2, 2, 20, 20),
        enabled=True,
        offscreen=False,
        focusable=True,
        focused=False,
        password=False,
        value=value,
        patterns=patterns,
        toggle_state=toggle_state,
        value_readonly=value_readonly,
    )


def _node(
    *,
    ref: str = "e1",
    name: str = "Name",
    value: str | None = "value",
    raw_value: str | None = None,
    focused: bool = False,
    states: tuple[str, ...] = (),
) -> Node:
    return Node(
        ref=ref,
        local_id=1,
        runtime_id=(1, 2),
        role="Edit",
        name=name,
        value=value,
        rect=Rect(2, 2, 20, 20),
        enabled=True,
        focused=focused,
        password=False,
        actions=("set",),
        states=states,
        raw_value=raw_value,
    )


class FakeUIA:
    def __init__(self, read, *, via: str = "InvokePattern", on_dispatch=None):
        self.read = read
        self.via = via
        self.on_dispatch = on_dispatch
        self.read_calls: list[int] = []
        self.dispatch_calls: list[dict] = []
        self.closed = False

    def read_window(self, hwnd: int) -> UiaRead:
        self.read_calls.append(hwnd)
        return self.read() if callable(self.read) else self.read

    def dispatch(self, hwnd: int, runtime_id: tuple[int, ...], action: str, **kwargs) -> DispatchOutcome:
        self.dispatch_calls.append(
            {"hwnd": hwnd, "runtime_id": runtime_id, "action": action, **kwargs}
        )
        if self.on_dispatch is not None:
            self.on_dispatch(action, kwargs)
        return DispatchOutcome(True, self.via)

    def close(self) -> None:
        self.closed = True


def _fake_engine(monkeypatch: pytest.MonkeyPatch, uia: FakeUIA, *, window: WindowInfo = WINDOW):
    calls: dict[str, list] = {"activate": [], "input": [], "capture": []}

    def ensure_foreground(hwnd: int, allow_activate: bool):
        calls["activate"].append((hwnd, allow_activate))
        return True, "OK"

    def record_input(kind: str, *args, **kwargs) -> None:
        calls["input"].append((kind, args, kwargs))

    frame = Image.new("RGB", (window.rect.w, window.rect.h), (18, 52, 86))

    def fake_capture(hwnd: int):
        calls["capture"].append(hwnd)
        return frame.copy(), "FakeCapture"

    monkeypatch.setattr(win32, "enable_dpi_awareness", lambda: True)
    monkeypatch.setattr(engine_mod, "_process_start", lambda pid: 1)
    monkeypatch.setattr(win32, "list_windows", lambda: [window])
    monkeypatch.setattr(
        win32,
        "get_window_info",
        lambda hwnd: window if hwnd == window.hwnd else None,
    )
    monkeypatch.setattr(win32, "integrity_differs", lambda hwnd: False)
    monkeypatch.setattr(win32, "is_foreground", lambda hwnd: False)
    monkeypatch.setattr(win32, "ensure_foreground", ensure_foreground)
    monkeypatch.setattr(win32, "window_at_point", lambda x, y: window.hwnd)
    monkeypatch.setattr(
        win32,
        "send_click",
        lambda *args, **kwargs: record_input("click", *args, **kwargs),
    )
    monkeypatch.setattr(
        win32,
        "send_keys",
        lambda *args, **kwargs: record_input("keys", *args, **kwargs),
    )
    monkeypatch.setattr(
        win32,
        "send_text",
        lambda *args, **kwargs: record_input("text", *args, **kwargs),
    )
    monkeypatch.setattr(capture, "capture_window", fake_capture)

    engine = Engine(uia)
    listed = engine.list_targets().payload
    assert listed["ok"] is True
    assert [row["target"] for row in listed["windows"]] == ["t1"]
    return engine, "t1", calls


def _wire_node(payload: dict, role: str, name: str) -> dict:
    matches = [
        node for node in payload["nodes"] if node["role"] == role and node["name"] == name
    ]
    assert len(matches) == 1, [(node["role"], node["name"]) for node in payload["nodes"]]
    return matches[0]


def test_auto_image_is_withheld_when_uia_read_is_incomplete(monkeypatch):
    read = UiaRead(
        nodes=(),
        complete=False,
        unreadable=1,
        scanned=3,
        error="provider timeout",
    )
    uia = FakeUIA(read)
    engine, target, calls = _fake_engine(monkeypatch, uia)

    result = engine.look(target, image="auto")
    payload = result.payload

    assert result.image is None
    assert "image" not in payload
    assert payload["views"] == []
    assert payload["coverage"]["complete"] is False
    assert payload["image_suppressed"] == (
        "Automatic screenshot withheld because the accessibility read was incomplete."
    )
    assert calls["capture"] == [WINDOW.hwnd]

    explicit = engine.look(target, image="always")
    assert isinstance(explicit.image, bytes)
    assert explicit.image.startswith(PNG_MAGIC)
    assert explicit.payload["image"]["mime"] == "image/png"
    assert len(explicit.payload["views"]) == 1
    assert explicit.payload["privacy_warning"].startswith(
        "The accessibility read was incomplete;"
    )
    assert calls["capture"] == [WINDOW.hwnd, WINDOW.hwnd]


@pytest.mark.parametrize(
    ("expect", "message"),
    [
        (
            {"bogus": True},
            "Invalid expect: expect[0]: claim has unknown key(s): bogus",
        ),
        (
            {"value": {"ref": "e1", "equals": 123}},
            "Invalid expect: expect[0]: value.equals must be a string",
        ),
        (
            [{"closed": True}, "not a claim"],
            "Invalid expect: expect[1]: a claim must be an object",
        ),
    ],
    ids=["unknown-key", "wrong-value-type", "second-item-not-object"],
)
def test_invalid_expect_is_bad_args_without_dispatch(monkeypatch, expect, message):
    button = _uia_node((10,), "Button", "Save")
    uia = FakeUIA(UiaRead((button,), True))
    engine, target, calls = _fake_engine(monkeypatch, uia)

    with pytest.raises(HarnessError) as raised:
        engine.act(
            target,
            action="press",
            ref="e1",
            expect=expect,
            foreground=True,
            wait_ms=50,
        )

    assert raised.value.code == "BAD_ARGS"
    assert raised.value.message == message
    assert uia.read_calls
    assert uia.dispatch_calls == []
    assert calls["activate"] == []
    assert calls["input"] == []


def test_watchdog_ambiguous_poison_blocks_only_the_same_baseline():
    watchdog = Watchdog(strike_limit=2)

    view = watchdog.record("press:save", "A", "A", "ambiguous")

    assert view == {"strikes": 0, "blocked": False, "oscillating": False}
    with pytest.raises(HarnessError) as raised:
        watchdog.check("press:save", "A")
    assert raised.value.code == "LOOP_BLOCKED"
    assert "ambiguous" in raised.value.message.lower()
    assert watchdog.check("press:save", "B") is None
    assert watchdog.check("press:other", "A") is None


def test_watchdog_already_never_clears_existing_strikes_or_poison():
    watchdog = Watchdog(strike_limit=2)
    watchdog.record("press:save", "A", "A", "unchanged")

    view = watchdog.record("press:save", "A", "A", "already")

    assert view["strikes"] == 1
    assert view["blocked"] is False
    assert watchdog.check("press:save", "A") is None

    watchdog.record("press:save", "A", "A", "unchanged")
    view = watchdog.record("press:save", "A", "A", "already")

    assert view["strikes"] == 2
    assert view["blocked"] is True
    with pytest.raises(HarnessError):
        watchdog.check("press:save", "A")

    poisoned = Watchdog()
    poisoned.record("press:save", "A", "A", "ambiguous")
    poisoned.record("press:save", "A", "A", "already")
    with pytest.raises(HarnessError):
        poisoned.check("press:save", "A")


def test_explicit_appears_already_true_still_dispatches_press(monkeypatch):
    button = _uia_node((10,), "Button", "Save", patterns=("invoke",))
    label = _uia_node((11,), "Text", "Saved")
    uia = FakeUIA(UiaRead((button, label), True))
    engine, target, calls = _fake_engine(monkeypatch, uia)
    observation = engine.look(target, image="never").payload
    save = _wire_node(observation, "Button", "Save")
    expect = {"appears": {"role": "Text", "name": "Saved"}}

    result = engine.act(
        target,
        action="press",
        ref=save["ref"],
        expect=expect,
        wait_ms=600,
    ).payload

    assert result["verdict"] == "confirmed"
    assert result["via"] == "InvokePattern"
    assert result["claim"] == [expect]
    assert result["claim_met"] is True
    assert len(uia.dispatch_calls) == 1
    assert uia.dispatch_calls[0]["runtime_id"] == (10,)
    assert uia.dispatch_calls[0]["action"] == "press"
    assert uia.dispatch_calls[0]["press_pattern"] == "invoke"
    assert calls["activate"] == []
    assert calls["input"] == []


def test_derived_set_claim_already_true_skips_dispatch(monkeypatch):
    edit = _uia_node(
        (20,),
        "Edit",
        "Name",
        patterns=("value",),
        value="already",
        value_readonly=False,
    )
    uia = FakeUIA(UiaRead((edit,), True), via="ValuePattern")
    engine, target, calls = _fake_engine(monkeypatch, uia)

    result = engine.act(
        target,
        action="set",
        ref="e1",
        text="already",
        wait_ms=50,
    ).payload

    assert result["verdict"] == "already"
    assert result["via"] is None
    assert result["probes"] == 0
    assert result["elapsed_ms"] == 0
    assert result["claim"] == [{"value": {"ref": "e1", "equals": "already"}}]
    assert result["claim_met"] is True
    assert result["watch"]["strikes"] == 0
    assert "nothing was sent" in result["evidence"]["message"]
    assert uia.dispatch_calls == []
    assert calls["activate"] == []
    assert calls["input"] == []


def test_explicit_state_claim_on_acted_ref_already_true_skips_dispatch(monkeypatch):
    edit = _uia_node(
        (20,),
        "Edit",
        "Name",
        patterns=("value",),
        value="already",
        value_readonly=False,
    )
    uia = FakeUIA(UiaRead((edit,), True), via="ValuePattern")
    engine, target, calls = _fake_engine(monkeypatch, uia)
    expect = {"value": {"ref": "e1", "equals": "already"}}

    result = engine.act(
        target,
        action="set",
        ref="e1",
        text="already",
        expect=expect,
        wait_ms=50,
    ).payload

    assert result["verdict"] == "already"
    assert result["via"] is None
    assert result["probes"] == 0
    assert result["claim"] == [expect]
    assert result["claim_met"] is True
    assert uia.dispatch_calls == []
    assert calls["activate"] == []
    assert calls["input"] == []


@pytest.mark.parametrize("claim_kind", ["value", "checked"])
def test_explicit_state_claim_on_other_control_does_not_skip_dispatch(
    monkeypatch, claim_kind
):
    button = _uia_node((10,), "Button", "Save", patterns=("invoke",))
    edit = _uia_node(
        (20,),
        "Edit",
        "Other value",
        patterns=("value",),
        value="held",
        value_readonly=False,
    )
    checkbox = _uia_node(
        (30,), "CheckBox", "Other checked", patterns=("toggle",), toggle_state=1
    )
    uia = FakeUIA(UiaRead((button, edit, checkbox), True))
    engine, target, calls = _fake_engine(monkeypatch, uia)
    observation = engine.look(target, image="never").payload
    save = _wire_node(observation, "Button", "Save")
    if claim_kind == "value":
        other = _wire_node(observation, "Edit", "Other value")
        expect = {"value": {"ref": other["ref"], "equals": "held"}}
    else:
        other = _wire_node(observation, "CheckBox", "Other checked")
        expect = {"checked": {"ref": other["ref"], "equals": True}}
    assert other["ref"] != save["ref"]
    assert uia.dispatch_calls == []

    result = engine.act(
        target,
        action="press",
        ref=save["ref"],
        expect=expect,
        wait_ms=600,
    ).payload

    assert result["verdict"] == "confirmed"
    assert result["via"] == "InvokePattern"
    assert result["claim"] == [expect]
    assert result["claim_met"] is True
    assert len(uia.dispatch_calls) == 1
    assert uia.dispatch_calls[0]["runtime_id"] == (10,)
    assert uia.dispatch_calls[0]["action"] == "press"
    assert uia.dispatch_calls[0]["press_pattern"] == "invoke"
    assert calls["activate"] == []
    assert calls["input"] == []


@pytest.mark.parametrize("chord", ["alt+f4", "ctrl+shift+esc", "alt+tab"])
def test_dangerous_keys_are_rejected_before_activation_or_input(monkeypatch, chord):
    uia = FakeUIA(UiaRead((), True))
    engine, target, calls = _fake_engine(monkeypatch, uia)

    with pytest.raises(HarnessError) as raised:
        engine.act(
            target,
            action="keys",
            keys=chord,
            foreground=True,
            wait_ms=50,
        )

    assert raised.value.code == "BAD_ARGS"
    assert "not allowed" in raised.value.message
    assert calls["activate"] == []
    assert calls["input"] == []
    assert calls["capture"] == []
    assert uia.read_calls == []
    assert uia.dispatch_calls == []


def test_safe_key_chord_still_validates():
    assert win32.validate_keys("ctrl+s") is None


def test_node_raw_value_preserves_exact_text_for_claims_and_signature():
    raw = "  " + ("R" * 170) + "  "
    visible = ("R" * 159) + "…"
    node = _node(value=visible, raw_value=raw)

    wire = node_wire(node)

    assert wire["value"] == visible
    assert "raw_value" not in wire
    assert raw not in json.dumps(wire)
    assert evaluate_claims(
        normalize_expect({"value": {"ref": "e1", "equals": raw}}),
        (node,),
        "Title",
        True,
    ) is True
    assert evaluate_claims(
        normalize_expect({"value": {"ref": "e1", "equals": "R" * 170}}),
        (node,),
        "Title",
        True,
    ) is False
    assert evaluate_claims(
        normalize_expect({"value": {"ref": "e1", "equals": visible}}),
        (node,),
        "Title",
        True,
    ) is False

    signature = state_signature((node,), "Title", True)
    assert signature == state_signature((node,), "Title", True)
    assert signature != state_signature((replace(node, raw_value=visible),), "Title", True)
    assert signature != state_signature((replace(node, raw_value="R" * 170),), "Title", True)


def test_engine_set_confirms_exact_raw_text_but_wire_truncates(monkeypatch):
    raw = "  " + ("Q" * 170) + "  "
    visible = ("Q" * 159) + "…"
    state = {"text": ""}

    def read() -> UiaRead:
        edit = _uia_node(
            (40,),
            "Edit",
            "Notes",
            patterns=("value",),
            value=state["text"],
            value_readonly=False,
        )
        return UiaRead((edit,), True)

    def on_dispatch(action: str, kwargs: dict) -> None:
        if action == "set":
            state["text"] = kwargs["text"]

    uia = FakeUIA(read, via="ValuePattern", on_dispatch=on_dispatch)
    engine, target, calls = _fake_engine(monkeypatch, uia)

    result = engine.act(
        target,
        action="set",
        ref="e1",
        text=raw,
        wait_ms=600,
    ).payload

    assert result["verdict"] == "confirmed"
    assert result["claim"] == [{"value": {"ref": "e1", "equals": raw}}]
    assert result["claim_met"] is True
    assert state["text"] == raw
    assert len(uia.dispatch_calls) == 1
    assert uia.dispatch_calls[0]["action"] == "set"
    assert uia.dispatch_calls[0]["text"] == raw
    assert calls["activate"] == []
    assert calls["input"] == []

    observation = engine.look(target, image="never").payload
    node = observation["nodes"][0]

    assert node["value"] == visible
    assert len(node["value"]) == 160
    assert "raw_value" not in node
    assert raw not in json.dumps(observation)


def test_state_signature_ignores_focused_only_change():
    node = _node(name="Steady", value="stable", focused=False, states=("checked",))
    focused = replace(node, focused=True)

    assert node_wire(node)["focused"] is False
    assert node_wire(focused)["focused"] is True
    assert state_signature((node,), "Title", True) == state_signature(
        (focused,), "Title", True
    )
    assert state_signature((node,), "Title", True) != state_signature(
        (replace(node, name="Renamed"),), "Title", True
    )
