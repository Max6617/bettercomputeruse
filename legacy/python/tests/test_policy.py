"""Pure unit tests for policy helpers, no desktop or timer dependencies."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bettercomputeruse.domain import HarnessError, Node, Rect, UiaNode  # noqa: E402
from bettercomputeruse.policy import (  # noqa: E402
    Watchdog,
    choose_press_pattern,
    derive_default_claims,
    derive_press_claim,
    derive_press_state,
    diff_nodes,
    evaluate_claims,
    node_wire,
    normalize_expect,
    state_signature,
)


def make_node(
    ref: str = "e2",
    *,
    runtime_id: tuple[int, ...] = (1, 2),
    role: str = "Edit",
    name: str = "Name box",
    value: str | None = "Northwind",
    enabled: bool = True,
    focused: bool = False,
    password: bool = False,
    states: tuple[str, ...] = (),
    actions: tuple[str, ...] = ("set-value", "focus"),
    rect: Rect | None = None,
    local_id: int = 1,
    depth: int = 1,
) -> Node:
    return Node(
        ref=ref,
        local_id=local_id,
        runtime_id=runtime_id,
        role=role,
        name=name,
        value=value,
        rect=rect or Rect(10, 20, 100, 24),
        enabled=enabled,
        focused=focused,
        password=password,
        actions=actions,
        states=states,
        depth=depth,
    )


def make_uia(
    role: str = "CheckBox",
    *,
    patterns: tuple[str, ...] = (),
    toggle_state: int | None = None,
    selected: bool | None = None,
    expand_state: int | None = None,
    name: str = "Control",
) -> UiaNode:
    return UiaNode(
        runtime_id=(7, 8),
        control_type=50000,
        role=role,
        name=name,
        automation_id="",
        class_name="",
        rect=Rect(0, 0, 20, 20),
        enabled=True,
        offscreen=False,
        focusable=True,
        focused=False,
        password=False,
        value=None,
        patterns=patterns,
        toggle_state=toggle_state,
        selected=selected,
        expand_state=expand_state,
    )


def evaluate(expect: object, nodes: tuple[Node, ...] = (), *, title: str = "Title", exists: bool = True, complete: bool = True):
    return evaluate_claims(normalize_expect(expect), nodes, title, exists, complete)


# ---------------------------------------------------------------------------
# normalize_expect


def test_normalize_none_and_empty_list_mean_no_claims():
    assert normalize_expect(None) == []
    assert normalize_expect([]) == []


def test_normalize_accepts_every_canonical_form():
    canonical = [
        {"value": {"ref": "e2", "equals": "Northwind"}},
        {"checked": {"ref": "e3", "equals": True}},
        {"selected": {"ref": "e3", "equals": False}},
        {"expanded": {"ref": "e3", "equals": True}},
        {"focused": {"ref": "e3", "equals": True}},
        {"enabled": {"ref": "e3", "equals": False}},
        {"appears": {"role": "Text", "name": "Saved"}},
        {"appears": {"name": "Saved"}},
        {"gone": {"ref": "e2"}},
        {"title": {"contains": "Saved"}},
        {"title": {"equals": "Exact title"}},
        {"closed": True},
    ]
    for claim in canonical:
        assert normalize_expect(claim) == [claim]
    assert normalize_expect(canonical) == canonical
    assert normalize_expect(canonical[-1]) == [{"closed": True}]


@pytest.mark.parametrize(
    ("shorthand", "canonical"),
    [
        ({"of": "e2", "value": "Northwind"}, {"value": {"ref": "e2", "equals": "Northwind"}}),
        ({"of": "e3", "checked": True}, {"checked": {"ref": "e3", "equals": True}}),
        ({"of": "e3", "selected": False}, {"selected": {"ref": "e3", "equals": False}}),
        ({"of": "e3", "expanded": True}, {"expanded": {"ref": "e3", "equals": True}}),
        ({"of": "e3", "focused": False}, {"focused": {"ref": "e3", "equals": False}}),
        ({"of": "e3", "enabled": True}, {"enabled": {"ref": "e3", "equals": True}}),
        ({"of": "e2", "absent": True}, {"gone": {"ref": "e2"}}),
        ({"title": "Saved"}, {"title": {"contains": "Saved"}}),
        ({"appears": {"name": "Saved"}}, {"appears": {"name": "Saved"}}),
    ],
)
def test_normalize_shorthands(shorthand, canonical):
    assert normalize_expect(shorthand) == [canonical]


def test_normalize_and_preserves_order_and_input():
    raw = [
        {"of": "e2", "value": "Northwind"},
        {"title": "Saved"},
        {"appears": {"role": "Text", "name": "Saved"}},
        {"closed": True},
    ]
    snapshot = json.dumps(raw, sort_keys=True)
    expected = [
        {"value": {"ref": "e2", "equals": "Northwind"}},
        {"title": {"contains": "Saved"}},
        {"appears": {"role": "Text", "name": "Saved"}},
        {"closed": True},
    ]
    result = normalize_expect(raw)
    assert result == expected
    assert json.dumps(raw, sort_keys=True) == snapshot
    assert normalize_expect(result) == expected
    assert result is not raw
    assert result[0] is not raw[0]


def test_normalize_preserves_string_spacing():
    claim = {"title": {"equals": "  Exact title  "}}
    assert normalize_expect(claim) == [claim]
    assert normalize_expect({"of": "e2", "value": " padded "}) == [
        {"value": {"ref": "e2", "equals": " padded "}}
    ]


@pytest.mark.parametrize(
    "raw",
    [
        "closed",
        7,
        True,
        (),
        [{"closed": True}, "not a dict"],
        [[]],
        {"of": "e2", "value": "x", "ref": "e3"},
    ],
)
def test_normalize_rejects_non_claim_shapes(raw):
    with pytest.raises(ValueError):
        normalize_expect(raw)


@pytest.mark.parametrize(
    "claim",
    [
        {},
        {"nope": True},
        {"closed": False},
        {"closed": "true"},
        {"closed": 1},
        {"closed": {}},
        {"closed": True, "category": "x"},
        {"closed": True, "gone": {"ref": "e2"}},
        {"closed": True, "title": {"contains": "x"}},
        {"of": "e2"},
        {"of": "e2", "value": "x", "checked": True},
        {"of": "e2", "absent": True, "value": "x"},
        {"of": "e2", "value": "x", "extra": 1},
        {"of": "e2", "title": "x"},
        {"of": "e2", "gone": True},
        {"of": 1, "value": "x"},
        {"of": "", "value": "x"},
        {"of": "   ", "value": "x"},
        {"of": "e2", "value": ""},
        {"of": "e2", "value": "   "},
        {"of": "e2", "value": 1},
        {"of": "e2", "value": True},
        {"of": "e2", "value": None},
        {"of": "e2", "checked": 1},
        {"of": "e2", "checked": "true"},
        {"of": "e2", "selected": None},
        {"of": "e2", "expanded": 0},
        {"of": "e2", "focused": "yes"},
        {"of": "e2", "enabled": []},
        {"of": "e2", "absent": False},
        {"of": "e2", "absent": 1},
        {"of": "e2", "absent": "yes"},
        {"value": "not an object"},
        {"value": {}},
        {"value": {"ref": "e2"}},
        {"value": {"equals": "x"}},
        {"value": {"ref": "", "equals": "x"}},
        {"value": {"ref": "e2", "equals": ""}},
        {"value": {"ref": "e2", "equals": "   "}},
        {"value": {"ref": "e2", "equals": False}},
        {"value": {"ref": "e2", "equals": "x", "extra": 1}},
        {"value": {"ref": 2, "equals": "x"}},
        {"checked": {}},
        {"checked": {"ref": "e2", "equals": 1}},
        {"checked": {"ref": "e2", "equals": "true"}},
        {"checked": {"ref": "e2", "equals": True, "extra": 1}},
        {"checked": {"ref": "e2"}},
        {"checked": {"equals": True}},
        {"selected": {"ref": "", "equals": True}},
        {"expanded": {"ref": "   ", "equals": False}},
        {"focused": {"ref": "e2", "equals": None}},
        {"enabled": {"ref": "e2", "equals": 0}},
        {"appears": "Saved"},
        {"appears": {}},
        {"appears": {"name": ""}},
        {"appears": {"name": "   "}},
        {"appears": {"name": 3}},
        {"appears": {"role": "Text"}},
        {"appears": {"role": "", "name": "Saved"}},
        {"appears": {"role": "   ", "name": "Saved"}},
        {"appears": {"role": 2, "name": "Saved"}},
        {"appears": {"name": "Saved", "extra": 1}},
        {"appears": {"name": "\x01"}},
        {"gone": {}},
        {"gone": {"ref": ""}},
        {"gone": {"ref": "   "}},
        {"gone": {"ref": "e2", "extra": 1}},
        {"gone": "e2"},
        {"gone": None},
        {"title": ""},
        {"title": "   "},
        {"title": 1},
        {"title": None},
        {"title": {}},
        {"title": {"contains": ""}},
        {"title": {"contains": "   "}},
        {"title": {"equals": ""}},
        {"title": {"equals": 1}},
        {"title": {"contains": "x", "equals": "x"}},
        {"title": {"contains": "x", "extra": 1}},
        {"title": {"unknown": "x"}},
        {"title": []},
        {"of": "e2", "value": "x", "title": "x"},
    ],
)
def test_normalize_rejects_bad_claims(claim):
    with pytest.raises(ValueError):
        normalize_expect(claim)


# ---------------------------------------------------------------------------
# evaluate_claims


def test_evaluate_all_true_claims_and_empty_and():
    nodes = (
        make_node("e2", value="Northwind", enabled=True, focused=True),
        make_node("e3", role="CheckBox", name="  Saved\n", states=("checked", "selected", "expanded")),
        make_node("e4", role="Button", name="Text"),
    )
    claims = normalize_expect(
        [
            {"of": "e2", "value": "Northwind"},
            {"of": "e2", "enabled": True},
            {"of": "e2", "focused": True},
            {"of": "e3", "checked": True},
            {"of": "e3", "selected": True},
            {"of": "e3", "expanded": True},
            {"appears": {"role": "checkBox", "name": "Saved"}},
            {"title": "Saved"},
        ]
    )
    assert evaluate_claims(claims, nodes, "Saved", True) is True
    assert evaluate_claims([], nodes, "Saved", True) is True


def test_evaluate_value_and_unknowns_never_raise_for_missing_target():
    nodes = (make_node("e2", value="Northwind"),)
    assert evaluate({"of": "e2", "value": "Northwind"}, nodes) is True
    assert evaluate({"of": "e2", "value": "Contoso"}, nodes) is False
    assert evaluate({"of": "missing", "value": "Northwind"}, nodes) is None
    for claim in (
        {"checked": {"ref": "missing", "equals": True}},
        {"focused": {"ref": "missing", "equals": True}},
        {"expanded": {"ref": "missing", "equals": False}},
        {"selected": {"ref": "missing", "equals": False}},
        {"enabled": {"ref": "missing", "equals": True}},
    ):
        assert evaluate(claim, nodes) is None


def test_evaluate_value_is_unknown_for_password_or_missing_value():
    password = make_node("e2", value="Secret sentinel", password=True)
    assert evaluate({"of": "e2", "value": "Secret sentinel"}, (password,)) is None
    assert evaluate({"of": "e2", "value": "wrong"}, (password,)) is None
    no_value = make_node("e2", value=None)
    assert evaluate({"of": "e2", "value": "Northwind"}, (no_value,)) is None
    assert evaluate({"of": "e2", "value": "wrong"}, (no_value,)) is None


@pytest.mark.parametrize(
    ("states", "expect", "result"),
    [
        (("checked",), True, True),
        (("checked",), False, False),
        (("unchecked",), False, True),
        (("unchecked",), True, False),
        (("indeterminate",), True, None),
        (("indeterminate",), False, None),
        ((), True, None),
        ((), False, None),
        (("checked", "indeterminate"), True, None),
        (("checked", "unchecked"), True, None),
    ],
)
def test_evaluate_checked_state(states, expect, result):
    node = make_node("e3", states=states)
    assert evaluate({"of": "e3", "checked": expect}, (node,)) is result


@pytest.mark.parametrize(
    ("states", "expect", "result"),
    [
        (("selected",), True, True),
        (("selected",), False, False),
        (("not-selected",), False, True),
        (("not-selected",), True, False),
        ((), True, None),
        ((), False, None),
        (("selected", "not-selected"), True, None),
    ],
)
def test_evaluate_selected_state(states, expect, result):
    node = make_node("e3", states=states)
    assert evaluate({"of": "e3", "selected": expect}, (node,)) is result


@pytest.mark.parametrize(
    ("states", "expect", "result"),
    [
        (("expanded",), True, True),
        (("expanded",), False, False),
        (("collapsed",), False, True),
        (("collapsed",), True, False),
        (("leaf",), False, True),
        (("leaf",), True, False),
        (("partially-expanded",), True, None),
        (("partially-expanded",), False, None),
        ((), True, None),
        ((), False, None),
        (("collapsed", "parallel"), False, True),
        (("expanded", "collapsed"), True, None),
        (("expanded", "leaf"), False, None),
    ],
)
def test_evaluate_expanded_state(states, expect, result):
    node = make_node("e3", states=states)
    assert evaluate({"of": "e3", "expanded": expect}, (node,)) is result


@pytest.mark.parametrize("field", ["enabled", "focused"])
def test_evaluate_enabled_and_focused(field):
    for actual in (True, False):
        node = make_node("e3", **{field: actual})
        for expected in (True, False):
            assert evaluate({"of": "e3", field: expected}, (node,)) is (actual == expected)


def test_evaluate_appears_cleans_names_and_role_casefold():
    nodes = (
        make_node("e2", role="Text", name="  Saved\n"),
        make_node("e3", role="Button", name="Saved"),
    )
    assert evaluate({"appears": {"role": "tExT", "name": "Saved"}}, nodes) is True
    assert evaluate({"appears": {"role": "Text", "name": "Saved\n"}}, nodes) is True
    assert evaluate({"appears": {"name": "Saved"}}, nodes) is True
    assert evaluate({"appears": {"name": "Save"}}, nodes) is False
    assert evaluate({"appears": {"role": "Edit", "name": "Saved"}}, nodes) is False
    assert evaluate({"appears": {"role": "Text", "name": "Saved"}}, nodes[1:]) is False
    assert evaluate({"appears": {"name": "Saved"}}, ()) is False


def test_evaluate_appears_accepts_any_role():
    nodes = (make_node("e2", role="CustomControl", name="Saved"),)
    assert evaluate({"appears": {"name": "Saved"}}, nodes) is True
    assert evaluate({"appears": {"role": "CustomControl", "name": "Saved"}}, nodes) is True


def test_evaluate_gone_tri_state_and_completeness():
    present = (make_node("e2"),)
    assert evaluate({"of": "e2", "absent": True}, present) is False
    assert evaluate({"of": "e2", "absent": True}, present, complete=False) is False
    assert evaluate({"of": "e2", "absent": True}, ()) is True
    assert evaluate({"of": "e2", "absent": True}, (), exists=False) is True
    assert evaluate({"of": "e2", "absent": True}, (), complete=False) is None


def test_evaluate_title_is_exact_and_untrimmed():
    node = (make_node(),)
    title = "  Saved\nfile  "
    assert evaluate({"title": {"contains": "Saved\nfile"}}, node, title=title) is True
    assert evaluate({"title": {"contains": "Saved file"}}, node, title=title) is False
    assert evaluate({"title": {"equals": title}}, node, title=title) is True
    assert evaluate({"title": {"equals": "Saved\nfile"}}, node, title=title) is False
    assert evaluate({"title": "Saved"}, node, title="Saved draft") is True
    assert evaluate({"title": "Saved"}, node, title="Unsaved") is False
    assert evaluate({"title": {"equals": "Saved"}}, node, title="Saved draft") is False


def test_evaluate_closed():
    assert evaluate({"closed": True}, (), exists=False) is True
    assert evaluate({"closed": True}, (), exists=True) is False
    assert evaluate({"closed": True}, (), exists=False, complete=False) is True


def test_evaluate_tri_valued_and_any_false_wins():
    true_value = make_node("e2", value="Northwind")
    indeterminate = make_node("e3", states=("indeterminate",))
    false_value = make_node("e4", value="Other")
    unknown_claim = {"of": "missing", "value": "x"}
    false_claim = {"of": "e4", "value": "Northwind"}
    true_claim = {"of": "e2", "value": "Northwind"}

    assert evaluate([true_claim, unknown_claim], (true_value,)) is None
    assert evaluate([unknown_claim, true_claim], (true_value,)) is None
    assert evaluate([true_claim, false_claim, unknown_claim], (true_value, false_value)) is False
    assert evaluate([unknown_claim, false_claim], (false_value,)) is False
    assert evaluate([true_claim, true_claim], (true_value,)) is True
    assert evaluate([{"of": "e3", "checked": True}, true_claim], (true_value, indeterminate)) is None
    assert evaluate([{"of": "e3", "checked": True}, false_claim], (true_value, indeterminate, false_value)) is False


# ---------------------------------------------------------------------------
# press pattern selection and derived claims


@pytest.mark.parametrize("role", ["RadioButton", "TabItem", "ListItem", "TreeItem", "MenuItem", "DataItem"])
def test_press_select_priority(role):
    node = make_uia(role, patterns=("invoke", "toggle", "expand", "select"), toggle_state=0, expand_state=0)
    assert choose_press_pattern(node) == "select"


def test_press_checkbox_toggle_priority():
    node = make_uia("CheckBox", patterns=("invoke", "select", "expand", "toggle"), toggle_state=0, expand_state=0)
    assert choose_press_pattern(node) == "toggle"


@pytest.mark.parametrize(
    ("expand_state", "patterns", "expected"),
    [
        (0, ("invoke", "expand"), "expand"),
        (2, ("invoke", "expand"), "expand"),
        (1, ("invoke", "expand"), "collapse"),
        (3, ("invoke", "expand"), "invoke"),
        (None, ("invoke", "expand"), "invoke"),
        (0, ("expand",), "expand"),
        (1, ("expand",), "collapse"),
        (2, ("expand",), "expand"),
    ],
)
def test_press_expand_and_invoke_priority(expand_state, patterns, expected):
    node = make_uia("Button", patterns=patterns, expand_state=expand_state)
    assert choose_press_pattern(node) == expected


def test_press_invoke_before_fallback_and_fallback_order():
    assert choose_press_pattern(make_uia("Button", patterns=("invoke", "select", "toggle"))) == "invoke"
    assert choose_press_pattern(make_uia("Button", patterns=("select", "toggle", "expand"))) == "toggle"
    assert choose_press_pattern(make_uia("Button", patterns=("expand", "select"))) == "select"
    assert choose_press_pattern(make_uia("Button", patterns=("expand",), expand_state=3)) == "expand"
    assert choose_press_pattern(make_uia("CheckBox", patterns=("value", "range"), toggle_state=0)) is None
    assert choose_press_pattern(make_uia("Button", patterns=())) is None


@pytest.mark.parametrize(
    ("pattern", "state", "expected"),
    [
        ("toggle", 0, ("checked", True)),
        ("toggle", 1, ("checked", False)),
        ("toggle", 2, None),
        ("toggle", None, None),
        ("select", False, ("selected", True)),
        ("select", True, ("selected", True)),
        ("select", None, None),
        ("expand", 0, ("expanded", True)),
        ("expand", 1, ("expanded", True)),
        ("expand", 2, None),
        ("expand", None, None),
        ("expand", 3, None),
        ("collapse", 1, ("expanded", False)),
        ("collapse", 0, ("expanded", False)),
        ("collapse", 2, None),
        ("collapse", None, None),
        ("collapse", 3, ("expanded", False)),
        ("invoke", 0, None),
        ("click", 0, None),
    ],
)
def test_derive_press_state(pattern, state, expected):
    if pattern == "select":
        node = make_uia("CheckBox", selected=state)
    elif pattern in ("expand", "collapse"):
        node = make_uia("CheckBox", expand_state=state)
    else:
        node = make_uia("CheckBox", toggle_state=state)
    assert derive_press_state(node, pattern) == expected
    assert derive_press_claim(node, pattern) == expected


def test_derive_default_set_claims():
    node = make_node("e2", value="Old")
    assert derive_default_claims("set", node, None, "Northwind") == [
        {"value": {"ref": "e2", "equals": "Northwind"}}
    ]
    assert derive_default_claims("set", node, None, "  padded  ") == [
        {"value": {"ref": "e2", "equals": "  padded  "}}
    ]
    assert derive_default_claims("set", node, None, None) is None
    # Empty and whitespace values are real edits; the read-back claim stays exact.
    assert derive_default_claims("set", node, None, "") == [{"value": {"ref": "e2", "equals": ""}}]
    assert derive_default_claims("set", node, None, "   ") == [{"value": {"ref": "e2", "equals": "   "}}]
    assert derive_default_claims("set", None, None, "Northwind") is None
    assert derive_default_claims("set", make_node("e2", password=True), None, "Northwind") is None


@pytest.mark.parametrize(
    ("states", "pattern", "expected"),
    [
        (("checked",), "toggle", [{"checked": {"ref": "e3", "equals": False}}]),
        (("unchecked",), "toggle", [{"checked": {"ref": "e3", "equals": True}}]),
        (("indeterminate",), "toggle", None),
        ((), "toggle", None),
        (("checked", "unchecked"), "toggle", None),
        (("selected",), "select", [{"selected": {"ref": "e3", "equals": True}}]),
        (("not-selected",), "select", [{"selected": {"ref": "e3", "equals": True}}]),
        ((), "select", None),
        (("expanded",), "select", None),
        (("expanded",), "expand", [{"expanded": {"ref": "e3", "equals": True}}]),
        (("collapsed",), "expand", [{"expanded": {"ref": "e3", "equals": True}}]),
        (("partially-expanded",), "expand", None),
        ((), "expand", None),
        (("expanded",), "collapse", [{"expanded": {"ref": "e3", "equals": False}}]),
        (("collapsed",), "collapse", [{"expanded": {"ref": "e3", "equals": False}}]),
        (("partially-expanded",), "collapse", None),
        ((), "collapse", None),
        (("leaf",), "expand", None),
        (("leaf",), "collapse", [{"expanded": {"ref": "e3", "equals": False}}]),
        (("checked", "expanded"), "invoke", None),
        (("checked", "expanded"), "click", None),
        (("checked", "expanded"), None, None),
    ],
)
def test_derive_default_press_claims(states, pattern, expected):
    node = make_node("e3", role="CheckBox", states=states)
    assert derive_default_claims("press", node, pattern, None) == expected


def test_derive_default_other_actions_and_missing_node():
    node = make_node("e3", role="CheckBox", states=("checked",))
    for action in ("click", "key", "press_key", "drag", "look", "type", "move"):
        assert derive_default_claims(action, node, "toggle", "x") is None
    for pattern in ("invoke", "click", "pointer", "value", ""):
        assert derive_default_claims("press", node, pattern, None) is None
    assert derive_default_claims("press", None, "toggle", None) is None
    # Derived claims are canonical and round-trip through the parser.
    claims = derive_default_claims("press", node, "toggle", None)
    assert normalize_expect(claims) == claims


# ---------------------------------------------------------------------------
# state_signature


def test_signature_is_deterministic_sha256_and_changes_with_semantics():
    base_node = make_node("e2", states=("checked",))
    nodes = (base_node, make_node("e3", role="Button", name="Save", value=None, states=("enabled",)))
    base = state_signature(nodes, "Title", True)
    assert base == state_signature(nodes, "Title", True)
    assert len(base) == 64 and all(ch in "0123456789abcdef" for ch in base)

    variants = [
        ((base_node,), "Other title", True, ""),
        (nodes, "Title", False, ""),
        (nodes, "Title", True, "peer-a"),
        ((replace(base_node, role="ComboBox"), nodes[1]), "Title", True, ""),
        ((replace(base_node, name="Renamed"), nodes[1]), "Title", True, ""),
        ((replace(base_node, value="Contoso"), nodes[1]), "Title", True, ""),
        ((replace(base_node, value=base_node.value, raw_value="Contoso"), nodes[1]), "Title", True, ""),
        ((replace(base_node, enabled=False), nodes[1]), "Title", True, ""),
        ((replace(base_node, states=("unchecked",)), nodes[1]), "Title", True, ""),
        ((replace(base_node, rect=Rect(11, 20, 100, 24)), nodes[1]), "Title", True, ""),
        ((replace(base_node, runtime_id=(99, 2)), nodes[1]), "Title", True, ""),
        ((base_node,), "Title", True, ""),
        ((nodes[1], nodes[0]), "Title", True, ""),
    ]
    for mutated_nodes, title, exists, peer in variants:
        assert state_signature(mutated_nodes, title, exists, peer) != base
    assert state_signature(nodes, "Title", True, "peer-a") == state_signature(nodes, "Title", True, "peer-a")


def test_signature_excludes_refs_transient_ids_and_actions_and_cleans_text():
    node = make_node("e2", name="Saved\n", value="Value", states=("checked", "focused"))
    other = replace(
        node,
        ref="e99",
        local_id=999,
        depth=12,
        actions=("completely", "different"),
        name="Saved",
        value="Value",
    )
    assert state_signature((node,), "Title", True) == state_signature((other,), "Title", True)
    focused = replace(node, focused=not node.focused)
    assert state_signature((node,), "Title", True) == state_signature((focused,), "Title", True)
    assert state_signature((node,), "Title", True) != state_signature((node,), "Title", False)


def test_signature_never_hashes_password_value_and_keeps_flag():
    sentinel = "PASSWORD-SENTINEL-9f3c"
    password = make_node("e2", name="Password", value=sentinel, password=True)
    other_secret = replace(password, value="DIFFERENT-SECRET-123")
    no_value = replace(password, value=None)
    clear = replace(password, password=False)

    signature = state_signature((password,), "Title", True)
    assert sentinel not in signature
    assert signature == state_signature((other_secret,), "Title", True)
    assert signature == state_signature((no_value,), "Title", True)
    assert signature != state_signature((clear,), "Title", True)
    # Once the node is no longer a password control, its value is semantic again.
    assert state_signature((clear,), "Title", True) != state_signature(
        (replace(clear, value="DIFFERENT-SECRET-123"),), "Title", True
    )


# ---------------------------------------------------------------------------
# node_wire and diff_nodes


def test_node_wire_is_compact_and_password_safe():
    node = make_node("e2", name=" Saved\n", value="Northwind", states=("checked",), actions=("toggle",))
    assert node_wire(node) == {
        "ref": "e2",
        "role": "Edit",
        "name": "Saved",
        "value": "Northwind",
        "enabled": True,
        "focused": False,
        "states": ["checked"],
        "actions": ["toggle"],
    }
    no_ref = node_wire(node, include_ref=False)
    assert "ref" not in no_ref
    assert no_ref == {key: value for key, value in node_wire(node).items() if key != "ref"}

    empty = make_node("e3", value=None)
    wire = node_wire(empty)
    assert "value" not in wire and "password" not in wire
    assert "value" not in node_wire(make_node("e4", value=""))

    secret = make_node("e5", value="SECRET-WIRE-123", password=True)
    secret_wire = node_wire(secret)
    assert secret_wire["password"] is True
    assert "value" not in secret_wire
    assert "SECRET-WIRE-123" not in json.dumps(secret_wire)


def test_diff_nodes_empty_and_simple_add_remove():
    first = make_node("e2", runtime_id=(1, 2))
    second = make_node("e3", runtime_id=(1, 3), role="Button", name="Save", value=None)
    assert diff_nodes(None, ()) == {"added": [], "removed": [], "changed": []}
    assert diff_nodes((first,), (first,)) == {"added": [], "removed": [], "changed": []}
    assert diff_nodes(None, (first, second)) == {
        "added": [node_wire(first), node_wire(second)],
        "removed": [],
        "changed": [],
    }
    assert diff_nodes((first, second), ()) == {"added": [], "removed": ["e2", "e3"], "changed": []}


def test_diff_nodes_matches_runtime_id_role_across_ref_rebinding():
    old = make_node("e2", runtime_id=(4, 5), value="Old", states=("unchecked",))
    new = replace(old, ref="e9", value="New", states=("checked",), enabled=False)
    delta = diff_nodes((old,), (new,))
    assert delta == {
        "added": [],
        "removed": [],
        "changed": [{"ref": "e9", "fields": ["value", "enabled", "states"], "value": "New"}],
    }


def test_diff_nodes_role_change_is_remove_and_add_even_with_same_runtime_id():
    old = make_node("e2", runtime_id=(4, 5), role="Edit")
    new = replace(old, ref="e3", role="Button")
    delta = diff_nodes((old,), (new,))
    assert delta["removed"] == ["e2"]
    assert delta["added"] == [node_wire(new)]
    assert delta["changed"] == []


def test_diff_nodes_falls_back_to_ref_only_for_empty_runtime_id():
    old = make_node("e2", runtime_id=(), value="Old")
    new = replace(old, value="New")
    assert diff_nodes((old,), (new,)) == {
        "added": [],
        "removed": [],
        "changed": [{"ref": "e2", "fields": ["value"], "value": "New"}],
    }
    moved_ref = replace(old, ref="e9")
    delta = diff_nodes((old,), (moved_ref,))
    assert delta["removed"] == ["e2"]
    assert delta["added"] == [node_wire(moved_ref)]
    assert delta["changed"] == []


def test_diff_nodes_changed_fields_follow_wire_order_and_value_is_optional():
    old = make_node("e2", name="Old name", value="Old", focused=False, actions=("a",), states=("unchecked",))
    new = replace(old, name="New name", value="New", focused=True, actions=("b",), states=("checked",))
    assert diff_nodes((old,), (new,)) == {
        "added": [],
        "removed": [],
        "changed": [
            {"ref": "e2", "fields": ["name", "value", "focused", "states", "actions"], "value": "New"}
        ],
    }
    cleared = replace(new, value=None)
    assert diff_nodes((new,), (cleared,)) == {
        "added": [],
        "removed": [],
        "changed": [{"ref": "e2", "fields": ["value"]}],
    }


def test_diff_nodes_password_values_never_leak():
    sentinel = "DELTA-PASSWORD-SENTINEL-42"
    old = make_node("e2", value="Old visible", password=False)
    secret = replace(old, value=sentinel, password=True)
    delta = diff_nodes((old,), (secret,))
    assert delta == {
        "added": [],
        "removed": [],
        "changed": [{"ref": "e2", "fields": ["value", "password"]}],
    }
    assert sentinel not in json.dumps(delta)

    changed_states = replace(secret, states=("checked",))
    delta = diff_nodes((secret,), (changed_states,))
    assert delta == {
        "added": [],
        "removed": [],
        "changed": [{"ref": "e2", "fields": ["states"]}],
    }
    assert sentinel not in json.dumps(delta)

    other_secret = replace(secret, value="ANOTHER-SECRET-77")
    assert diff_nodes((secret,), (other_secret,)) == {"added": [], "removed": [], "changed": []}


def test_diff_nodes_added_password_node_omits_value():
    sentinel = "ADDED-PASSWORD-SENTINEL-88"
    secret = make_node("e9", value=sentinel, password=True)
    delta = diff_nodes((), (secret,))
    assert delta["added"] == [node_wire(secret)]
    assert delta["added"][0]["password"] is True
    assert "value" not in delta["added"][0]
    assert sentinel not in json.dumps(delta)


# ---------------------------------------------------------------------------
# Watchdog


def test_watchdog_first_second_unchanged_then_check_blocks():
    watchdog = Watchdog()
    assert watchdog.check("press:e3", "S0") is None
    first = watchdog.record("press:e3", "S0", "S0", "unchanged")
    assert first == {"strikes": 1, "blocked": False, "oscillating": False}
    assert watchdog.check("press:e3", "S0") is None
    assert watchdog.record("press:e3", "S0", "S0", "unchanged") == {
        "strikes": 2,
        "blocked": True,
        "oscillating": False,
        "hint": "The same action produced only unchanged results from this state. Try a different action, target, or route.",
    }
    with pytest.raises(HarnessError) as caught:
        watchdog.check("press:e3", "S0")
    error = caught.value
    assert error.code == "LOOP_BLOCKED"
    assert "press:e3" in error.message and error.message
    assert error.hint
    assert error.as_dict()["error"]["code"] == "LOOP_BLOCKED"
    # Re-observing (calling check again) changes nothing; a new baseline is allowed.
    with pytest.raises(HarnessError):
        watchdog.check("press:e3", "S0")
    assert watchdog.check("press:e3", "S1") is None
    with pytest.raises(HarnessError):
        watchdog.check("press:e3", "S0")


def test_watchdog_different_key_is_separate_memory():
    watchdog = Watchdog()
    watchdog.record("a", "S0", "S0", "unchanged")
    watchdog.record("a", "S0", "S0", "unchanged")
    assert watchdog.check("b", "S0") is None
    view = watchdog.record("b", "S0", "S0", "unchanged")
    assert view["strikes"] == 1 and view["blocked"] is False
    with pytest.raises(HarnessError):
        watchdog.check("a", "S0")
    assert watchdog.check("b", "S0") is None


def test_watchdog_baseline_change_resets_strikes_to_one():
    watchdog = Watchdog(strike_limit=2)
    assert watchdog.record("k", "S0", "S0", "unchanged")["strikes"] == 1
    view = watchdog.record("k", "S1", "S1", "unchanged")
    assert view["strikes"] == 1 and view["blocked"] is False
    assert watchdog.check("k", "S1") is None
    assert watchdog.check("k", "S0") is None
    assert watchdog.record("k", "S1", "S1", "unchanged")["strikes"] == 2
    with pytest.raises(HarnessError):
        watchdog.check("k", "S1")
    assert watchdog.check("k", "S0") is None


@pytest.mark.parametrize("verdict", ["confirmed", "changed"])
def test_watchdog_confirmed_or_changed_clears_only_its_key_and_appends_history(verdict):
    watchdog = Watchdog()
    watchdog.record("a", "S0", "S0", "unchanged")
    watchdog.record("a", "S0", "S0", "unchanged")
    watchdog.record("b", "B0", "B0", "unchanged")
    view = watchdog.record("a", "S0", "S1", verdict)
    assert view == {"strikes": 0, "blocked": False, "oscillating": False}
    assert watchdog.check("a", "S0") is None
    assert watchdog.check("b", "B0") is None
    assert watchdog.record("b", "B0", "B1", "unchanged")["strikes"] == 2
    assert list(watchdog._after) == ["S0", "S0", "B0", "S1", "B1"]


def test_watchdog_already_never_clears_strikes_and_is_not_a_stable_history_entry():
    watchdog = Watchdog(history=4, strike_limit=3)
    assert watchdog.record("k", "S0", "A", "changed")["strikes"] == 0
    assert watchdog.record("k", "A", "B", "changed")["strikes"] == 0
    view = watchdog.record("k", "B", "IGNORED", "already")
    assert view == {"strikes": 0, "blocked": False, "oscillating": False}
    assert list(watchdog._after) == ["A", "B"]
    assert watchdog.record("k", "B", "A", "changed")["oscillating"] is False
    view = watchdog.record("k", "A", "B", "changed")
    assert view["oscillating"] is True and view["strikes"] == 0

    # already sends nothing, so it must not clear an existing strike or block.
    blocked = Watchdog(strike_limit=2)
    blocked.record("x", "X0", "X0", "unchanged")
    blocked.record("x", "X0", "X0", "unchanged")
    already = blocked.record("x", "X0", "X0", "already")
    assert already["strikes"] == 2 and already["blocked"] is True
    with pytest.raises(HarnessError):
        blocked.check("x", "X0")


@pytest.mark.parametrize("verdict", ["ambiguous", "closed"])
def test_watchdog_ambiguous_or_closed_add_no_strike_and_no_history(verdict):
    watchdog = Watchdog(strike_limit=2, history=8)
    watchdog.record("k", "S0", "A", "unchanged")
    view = watchdog.record("k", "S0", "IGNORED", verdict)
    assert view == {"strikes": 1, "blocked": False, "oscillating": False}
    assert list(watchdog._after) == ["A"]
    if verdict == "ambiguous":
        with pytest.raises(HarnessError):
            watchdog.check("k", "S0")
        assert watchdog.check("k", "S1") is None
    else:
        assert watchdog.check("k", "S0") is None

    fresh = Watchdog()
    assert fresh.record("new", "S0", "IGNORED", verdict) == {"strikes": 0, "blocked": False, "oscillating": False}
    assert list(fresh._after) == []
    if verdict == "ambiguous":
        with pytest.raises(HarnessError):
            fresh.check("new", "S0")
    else:
        assert fresh.check("new", "S0") is None


def test_watchdog_history_ignores_ambiguous_and_closed_when_oscillating():
    watchdog = Watchdog(strike_limit=2, history=4)
    assert watchdog.record("k", "S0", "A", "changed")["strikes"] == 0
    assert watchdog.record("k", "A", "B", "changed")["strikes"] == 0
    amb = watchdog.record("k", "B", "AMB", "ambiguous")
    assert amb["strikes"] == 0 and amb["oscillating"] is False
    assert watchdog.record("k", "B", "A", "changed")["strikes"] == 0
    closed = watchdog.record("k", "A", "CLOSED", "closed")
    assert closed["strikes"] == 0 and closed["oscillating"] is False
    view = watchdog.record("k", "A", "B", "changed")
    assert view["strikes"] == 0
    assert view["blocked"] is False
    assert view["oscillating"] is True
    assert "oscillat" in view["hint"].lower()
    assert list(watchdog._after) == ["A", "B", "A", "B"]
    assert watchdog.check("k", "A") is None


def test_watchdog_oscillation_a_b_a_b_is_advisory_and_requires_distinct_states():
    watchdog = Watchdog(history=8)
    assert watchdog.record("k", "A", "A", "changed")["oscillating"] is False
    assert watchdog.record("k", "A", "B", "changed")["oscillating"] is False
    assert watchdog.record("k", "B", "A", "changed")["oscillating"] is False
    fourth = watchdog.record("k", "A", "B", "changed")
    assert fourth["strikes"] == 0 and fourth["blocked"] is False
    assert fourth["oscillating"] is True and fourth["hint"]
    assert watchdog.check("k", "anything") is None

    repeated = Watchdog(history=8)
    for index in range(4):
        view = repeated.record("k", f"S{index}", "SAME", "changed")
    assert view["oscillating"] is False
    assert "hint" not in view

    not_alternating = Watchdog(history=4)
    for after in ("A", "B", "A", "A"):
        view = not_alternating.record("k", "x", after, "changed")
    assert view["oscillating"] is False
    for after in ("A", "A", "B", "B"):
        view = not_alternating.record("k", "x", after, "changed")
    assert view["oscillating"] is False

    short_memory = Watchdog(history=3)
    for after in ("A", "B", "A", "B"):
        view = short_memory.record("k", "x", after, "changed")
    assert view["oscillating"] is False


def test_watchdog_history_is_bounded_and_reset_clears_everything():
    watchdog = Watchdog(strike_limit=2, history=8)
    for index in range(25):
        watchdog.record("k", f"S{index}", f"A{index}", "changed")
    assert len(watchdog._after) <= 8
    watchdog.record("k", "S", "S", "unchanged")
    watchdog.record("k", "S", "S", "unchanged")
    with pytest.raises(HarnessError):
        watchdog.check("k", "S")
    watchdog.record("k", "S", "A", "changed")
    watchdog.record("k", "A", "B", "changed")
    watchdog.record("k", "B", "A", "changed")
    assert watchdog.record("k", "A", "B", "changed")["oscillating"] is True
    assert watchdog.check("k", "S") is None
    watchdog.reset()
    assert watchdog.check("k", "A") is None
    assert len(watchdog._after) == 0
    assert watchdog.record("k", "A", "A", "unchanged") == {"strikes": 1, "blocked": False, "oscillating": False}
    assert len(watchdog._after) == 1


def test_watchdog_custom_limit_blocks_third_unchanged_and_rejects_unknown_verdict():
    watchdog = Watchdog(strike_limit=3)
    assert watchdog.record("k", "S", "S", "unchanged")["blocked"] is False
    assert watchdog.record("k", "S", "S", "unchanged")["blocked"] is False
    assert watchdog.check("k", "S") is None
    view = watchdog.record("k", "S", "S", "unchanged")
    assert view["strikes"] == 3 and view["blocked"] is True and view["hint"]
    with pytest.raises(HarnessError):
        watchdog.check("k", "S")
    with pytest.raises(ValueError):
        watchdog.record("k", "S", "S", "maybe")
    with pytest.raises(ValueError):
        Watchdog(strike_limit=0)
    with pytest.raises(ValueError):
        Watchdog(history=-1)
