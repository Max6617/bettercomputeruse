"""Pure, deterministic claim, signature, diff, and loop-policy helpers."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict, deque
from dataclasses import dataclass

from .domain import HarnessError, Node, UiaNode, clean_text

__all__ = [
    "normalize_expect",
    "evaluate_claims",
    "choose_press_pattern",
    "derive_press_state",
    "derive_press_claim",
    "derive_default_claims",
    "state_signature",
    "diff_nodes",
    "node_wire",
    "Watchdog",
]

TEXT_LIMIT = 512
PROPERTY_CLAIMS = ("value", "checked", "selected", "expanded", "focused", "enabled")
BOOL_PROPERTY_CLAIMS = frozenset(PROPERTY_CLAIMS) - {"value"}
CLAIM_VARIANTS = frozenset((*PROPERTY_CLAIMS, "appears", "gone", "title", "closed"))
SHORTHAND_VARIANTS = frozenset((*PROPERTY_CLAIMS, "absent"))
SELECT_ROLES = frozenset(("RadioButton", "TabItem", "ListItem", "TreeItem", "MenuItem", "DataItem"))
# Order is the wire order, the diff field order, and the hash's field order.
WIRE_FIELDS = ("role", "name", "value", "enabled", "focused", "password", "states", "actions")


def _require_text(value: object, label: str, *, cleaned: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    checked = clean_text(value, TEXT_LIMIT) if cleaned else value.strip()
    if not checked:
        raise ValueError(f"{label} must not be empty")
    return value


def _require_ref(value: object, label: str = "ref") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty element reference")
    return value


def _require_object(value: object, label: str, allowed: set[str], required: set[str]) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"{label} has unknown key(s): {', '.join(sorted(map(str, unknown)))}")
    missing = required - set(value)
    if missing:
        raise ValueError(f"{label} is missing key(s): {', '.join(sorted(missing))}")
    return value


def _normalize_property(name: str, payload: object) -> dict:
    if name == "value":
        data = _require_object(payload, name, {"ref", "equals"}, {"ref", "equals"})
        ref = _require_ref(data["ref"], f"{name}.ref")
        equals = _require_text(data["equals"], f"{name}.equals")
    else:
        data = _require_object(payload, name, {"ref", "equals"}, {"ref", "equals"})
        ref = _require_ref(data["ref"], f"{name}.ref")
        equals = data["equals"]
        if not isinstance(equals, bool):
            raise ValueError(f"{name}.equals must be a boolean")
    return {name: {"ref": ref, "equals": equals}}


def _normalize_claim(claim: object) -> dict:
    if not isinstance(claim, dict):
        raise ValueError("a claim must be an object")
    if not claim:
        raise ValueError("a claim cannot be empty")

    if "of" in claim:
        unknown = set(claim) - {"of"} - SHORTHAND_VARIANTS
        if unknown:
            raise ValueError(f"claim has unknown key(s): {', '.join(sorted(map(str, unknown)))}")
        variants = [key for key in claim if key != "of"]
        if len(variants) != 1:
            raise ValueError("a claim needs exactly one variant key")
        variant = variants[0]
        ref = _require_ref(claim["of"], "of")
        value = claim[variant]
        if variant == "absent":
            if value is not True:
                raise ValueError("absent must be true")
            return {"gone": {"ref": ref}}
        if variant == "value":
            return _normalize_property("value", {"ref": ref, "equals": _require_text(value, "value")})
        if not isinstance(value, bool):
            raise ValueError(f"{variant} must be a boolean")
        return {variant: {"ref": ref, "equals": value}}

    unknown = set(claim) - CLAIM_VARIANTS
    if unknown:
        raise ValueError(f"claim has unknown key(s): {', '.join(sorted(map(str, unknown)))}")
    variants = [key for key in claim if key in CLAIM_VARIANTS]
    if len(variants) != 1:
        raise ValueError("a claim needs exactly one variant key")
    variant = variants[0]
    payload = claim[variant]

    if variant in PROPERTY_CLAIMS:
        return _normalize_property(variant, payload)

    if variant == "appears":
        data = _require_object(payload, "appears", {"role", "name"}, {"name"})
        name = _require_text(data["name"], "appears.name", cleaned=True)
        if "role" in data:
            role = _require_text(data["role"], "appears.role")
            return {"appears": {"role": role, "name": name}}
        return {"appears": {"name": name}}

    if variant == "gone":
        data = _require_object(payload, "gone", {"ref"}, {"ref"})
        return {"gone": {"ref": _require_ref(data["ref"], "gone.ref")}}

    if variant == "title":
        if isinstance(payload, str):
            return {"title": {"contains": _require_text(payload, "title")}}
        data = _require_object(payload, "title", {"contains", "equals"}, set())
        if len(data) != 1:
            raise ValueError("title needs exactly one of contains or equals")
        key, value = next(iter(data.items()))
        return {"title": {key: _require_text(value, f"title.{key}")}}

    if payload is not True:
        raise ValueError("closed must be true")
    return {"closed": True}


def normalize_expect(expect: object) -> list[dict]:
    """Validate an optional claim or AND-list and return fresh canonical claims."""

    if expect is None:
        return []
    if isinstance(expect, dict):
        raw = [expect]
    elif isinstance(expect, list):
        raw = expect
    else:
        raise ValueError("expect must be a claim object or a list of claim objects")
    normalized: list[dict] = []
    for position, claim in enumerate(raw):
        try:
            normalized.append(_normalize_claim(claim))
        except ValueError as exc:
            raise ValueError(f"expect[{position}]: {exc}") from None
    return normalized


def _state_bool(states: tuple[str, ...], true_token: str, false_token: str, unknown_tokens: tuple[str, ...] = ()) -> bool | None:
    if any(token in states for token in unknown_tokens):
        return None
    values = set()
    if true_token in states:
        values.add(True)
    if false_token in states:
        values.add(False)
    if len(values) != 1:
        return None
    return values.pop()


def _expanded_state(states: tuple[str, ...]) -> bool | None:
    if "partially-expanded" in states:
        return None
    values = set()
    if "expanded" in states:
        values.add(True)
    if "collapsed" in states or "leaf" in states:
        values.add(False)
    if len(values) != 1:
        return None
    return values.pop()


def _node_value(node: Node) -> str | bool | None:
    if node.password or node.value is None:
        return None
    return node.raw_value if node.raw_value is not None else node.value


def _evaluate_claim(claim: dict, nodes: tuple[Node, ...], index: dict[str, Node], title: str, exists: bool, complete: bool) -> bool | None:
    if not isinstance(claim, dict) or len(claim) != 1:
        return None
    variant, payload = next(iter(claim.items()))
    if variant == "closed":
        return not exists
    if not isinstance(payload, dict):
        return None

    if variant in ("appears", "title"):
        if variant == "appears":
            wanted_name = clean_text(payload.get("name"), TEXT_LIMIT)
            role = payload.get("role")
            wanted_role = role.casefold() if isinstance(role, str) else None
            found = any(
                (wanted_role is None or node.role.casefold() == wanted_role)
                and clean_text(node.name, TEXT_LIMIT) == wanted_name
                for node in nodes
            )
            # A partial tree can omit the new control. Only a positive match is
            # conclusive; absence is usable only from a complete read.
            if not found and not complete and exists:
                return None
            return found
        if variant == "title":
            if "contains" in payload and isinstance(payload["contains"], str):
                return payload["contains"] in title
            if "equals" in payload and isinstance(payload["equals"], str):
                return title == payload["equals"]
            return None

    ref = payload.get("ref")
    if not isinstance(ref, str):
        return None
    if variant == "gone":
        if ref in index:
            return False
        return None if not complete else True
    node = index.get(ref)
    if node is None:
        return None
    if variant == "checked":
        actual = _state_bool(node.states, "checked", "unchecked", ("indeterminate",))
    elif variant == "selected":
        actual = _state_bool(node.states, "selected", "not-selected")
    elif variant == "expanded":
        actual = _expanded_state(node.states)
    elif variant == "focused":
        actual = node.focused
    elif variant == "enabled":
        actual = node.enabled
    elif variant == "value":
        actual = _node_value(node)
    else:
        return None
    if actual is None:
        return None
    return actual == payload.get("equals")


def evaluate_claims(claims: list[dict], nodes: tuple[Node, ...], title: str, exists: bool, complete: bool = True) -> bool | None:
    """Evaluate canonical claims in tri-valued AND logic; absent targets are unknown."""

    index = {node.ref: node for node in nodes}
    unknown = False
    for claim in claims:
        result = _evaluate_claim(claim, nodes, index, title, exists, complete)
        if result is False:
            return False
        if result is None:
            unknown = True
    return None if unknown else True


def choose_press_pattern(node: UiaNode) -> str | None:
    """Choose a deterministic UIA pattern for press, never a pointer fallback."""

    patterns = node.patterns
    if "toggle" in patterns and node.role == "CheckBox":
        return "toggle"
    if "select" in patterns and node.role in SELECT_ROLES:
        return "select"
    if "expand" in patterns and node.expand_state in (0, 2):
        return "expand"
    if "expand" in patterns and node.expand_state == 1:
        return "collapse"
    if "invoke" in patterns:
        return "invoke"
    for pattern in ("toggle", "select", "expand"):
        if pattern in patterns:
            return pattern
    return None


def derive_press_state(node: UiaNode, pattern: str) -> tuple[str, bool] | None:
    """Return the (property, desired value) press claim implied by the baseline."""

    if pattern == "toggle":
        if node.toggle_state == 0:
            return ("checked", True)
        if node.toggle_state == 1:
            return ("checked", False)
        return None
    if pattern == "select":
        return None if node.selected is None else ("selected", True)
    if pattern == "expand":
        return ("expanded", True) if node.expand_state in (0, 1) else None
    if pattern == "collapse":
        return ("expanded", False) if node.expand_state in (0, 1, 3) else None
    return None


# The parent contract renamed the ref-less UiaNode helper to derive_press_state.
derive_press_claim = derive_press_state


def _expand_from_states(states: tuple[str, ...]) -> str | None:
    if "partially-expanded" in states:
        return None
    expanded = "expanded" in states
    collapsed = "collapsed" in states
    leaf = "leaf" in states
    if expanded and (collapsed or leaf):
        return None
    if expanded:
        return "expanded"
    if collapsed or leaf:
        return "collapsed" if collapsed else "leaf"
    return None


def derive_default_claims(action: str, node: Node | None, pattern: str | None, text: str | None) -> list[dict] | None:
    """Derive intrinsic post-state claims for set and UIA press actions."""

    if action == "set":
        if node is None or node.password or not isinstance(text, str):
            return None
        return [{"value": {"ref": node.ref, "equals": text}}]
    if action != "press" or node is None:
        return None

    if pattern == "toggle":
        baseline = _state_bool(node.states, "checked", "unchecked", ("indeterminate",))
        if baseline is None:
            return None
        return [{"checked": {"ref": node.ref, "equals": not baseline}}]
    if pattern == "select":
        if _state_bool(node.states, "selected", "not-selected") is None:
            return None
        return [{"selected": {"ref": node.ref, "equals": True}}]
    if pattern == "expand":
        if _expand_from_states(node.states) not in ("expanded", "collapsed"):
            return None
        return [{"expanded": {"ref": node.ref, "equals": True}}]
    if pattern == "collapse":
        if _expand_from_states(node.states) not in ("expanded", "collapsed", "leaf"):
            return None
        return [{"expanded": {"ref": node.ref, "equals": False}}]
    return None


def _safe_value(node: Node) -> str | None:
    if node.password or node.value is None:
        return None
    return clean_text(node.value, TEXT_LIMIT)


def state_signature(nodes: tuple[Node, ...], title: str, exists: bool, peer_fingerprint: str = "") -> str:
    """Hash ordered semantic state; refs and transient identifiers stay out."""

    payload = {
        "title": title,
        "exists": exists,
        "peer_fingerprint": peer_fingerprint,
        "nodes": [
            {
                "runtime_id": list(node.runtime_id),
                "role": node.role,
                "name": clean_text(node.name, TEXT_LIMIT),
                "value": None if node.password else (node.raw_value if node.raw_value is not None else node.value),
                "enabled": node.enabled,
                "password": node.password,
                "states": sorted(node.states),
                "rect": [node.rect.x, node.rect.y, node.rect.w, node.rect.h],
            }
            for node in nodes
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _wire_values(node: Node) -> dict:
    values: dict = {
        "role": node.role,
        "name": clean_text(node.name, TEXT_LIMIT),
    }
    safe_value = _safe_value(node)
    if safe_value:
        values["value"] = safe_value
    values["enabled"] = node.enabled
    values["focused"] = node.focused
    if node.password:
        values["password"] = True
    values["states"] = list(node.states)
    values["actions"] = list(node.actions)
    return values


def node_wire(node: Node, include_ref: bool = True) -> dict:
    """Return the compact model-visible node shape, with password values omitted."""

    values = _wire_values(node)
    wire: dict = {}
    if include_ref:
        wire["ref"] = node.ref
    for field in WIRE_FIELDS:
        if field in values:
            wire[field] = values[field]
    return wire


def _identity(node: Node) -> tuple:
    if node.runtime_id:
        return ("runtime_id", tuple(node.runtime_id), node.role)
    return ("ref", node.ref)


def diff_nodes(before: tuple[Node, ...] | None, after: tuple[Node, ...]) -> dict:
    """Return bounded added/removed/changed deltas matched by stable identity."""

    old_nodes = tuple(before) if before is not None else ()
    new_nodes = tuple(after)
    buckets: dict[tuple, deque] = defaultdict(deque)
    for position, node in enumerate(old_nodes):
        buckets[_identity(node)].append((position, node))

    matched: set[int] = set()
    added: list[dict] = []
    changed: list[dict] = []
    for new_node in new_nodes:
        bucket = buckets.get(_identity(new_node))
        if not bucket:
            added.append(node_wire(new_node))
            continue
        position, old_node = bucket.popleft()
        matched.add(position)
        old_values = _wire_values(old_node)
        new_values = _wire_values(new_node)
        fields = [field for field in WIRE_FIELDS if old_values.get(field) != new_values.get(field)]
        if fields:
            entry: dict = {"ref": new_node.ref, "fields": fields}
            if "value" in fields and "value" in new_values:
                entry["value"] = new_values["value"]
            changed.append(entry)

    removed = [old_nodes[position].ref for position in range(len(old_nodes)) if position not in matched]
    return {"added": added, "removed": removed, "changed": changed}


@dataclass(slots=True)
class _Strike:
    baseline: str
    count: int


class Watchdog:
    """Strike memory for dispatched attempts; only check() refuses work."""

    def __init__(self, strike_limit: int = 2, history: int = 8):
        if isinstance(strike_limit, bool) or not isinstance(strike_limit, int) or strike_limit < 1:
            raise ValueError("strike_limit must be a positive integer")
        if isinstance(history, bool) or not isinstance(history, int) or history < 0:
            raise ValueError("history must be a non-negative integer")
        self.strike_limit = strike_limit
        self.history = history
        self._strikes: dict[str, _Strike] = {}
        self._poisoned: dict[str, str] = {}
        self._after: deque[str] = deque(maxlen=history)

    def _oscillating(self) -> bool:
        recent = self._after
        return len(recent) >= 4 and recent[-4] == recent[-2] and recent[-3] == recent[-1] and recent[-4] != recent[-3]

    def _view(self, key: str) -> dict:
        entry = self._strikes.get(key)
        count = entry.count if entry is not None else 0
        blocked = count >= self.strike_limit
        oscillating = self._oscillating()
        view = {"strikes": count, "blocked": blocked, "oscillating": oscillating}
        hints: list[str] = []
        if blocked:
            hints.append("The same action produced only unchanged results from this state. Try a different action, target, or route.")
        if oscillating:
            hints.append("State is oscillating: the last four stable states alternate A-B-A-B. Stop and re-plan instead of repeating this cycle.")
        if hints:
            view["hint"] = " ".join(hints)
        return view

    def check(self, key: str, baseline_signature: str) -> None:
        """Refuse a repeated dispatched action after its unchanged strike limit."""

        if self._poisoned.get(key) == baseline_signature:
            raise HarnessError(
                "LOOP_BLOCKED",
                "The previous attempt of this action was ambiguous (it may have been delivered).",
                "Re-observe and change state, target, or route before trying again. The identical retry from this state is blocked.",
            )
        entry = self._strikes.get(key)
        if entry is not None and entry.baseline == baseline_signature and entry.count >= self.strike_limit:
            raise HarnessError(
                "LOOP_BLOCKED",
                f"Action {key!r} has produced {entry.count} consecutive unchanged results from the same baseline state.",
                "Re-observe and choose a different action, target, or route. Repeating this action from this state is blocked.",
            )

    def record(self, key: str, baseline_signature: str, after_signature: str, verdict: str) -> dict:
        """Record one dispatched attempt and return the current strike view."""

        if verdict == "unchanged":
            entry = self._strikes.get(key)
            count = entry.count + 1 if entry is not None and entry.baseline == baseline_signature else 1
            self._strikes[key] = _Strike(baseline_signature, count)
            self._poisoned.pop(key, None)
            self._after.append(after_signature)
        elif verdict in ("confirmed", "changed"):
            self._strikes.pop(key, None)
            self._poisoned.pop(key, None)
            self._after.append(after_signature)
        elif verdict == "already":
            # No input was sent. Observing an already-true claim must never
            # erase a strike or a retry poison for any action.
            pass
        elif verdict == "ambiguous":
            # A lost/ambiguous dispatch may have reached the app. Block only
            # the identical action from the same baseline until state changes.
            self._poisoned[key] = baseline_signature
        elif verdict == "closed":
            pass
        else:
            raise ValueError(f"unknown verdict: {verdict!r}")
        return self._view(key)

    def reset(self) -> None:
        """Clear all strike memory and recent stable-state signatures."""

        self._strikes.clear()
        self._poisoned.clear()
        self._after.clear()
