"""Shared, OS-independent records for the bettercomputeruse MCP server."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Rect:
    """Physical pixels in desktop or window coordinates: x, y, width, height."""

    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def area(self) -> int:
        return max(0, self.w) * max(0, self.h)

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.right and self.y <= y < self.bottom

    def as_list(self) -> list[int]:
        return [self.x, self.y, self.w, self.h]

    @classmethod
    def from_list(cls, value: list[int] | tuple[int, ...]) -> "Rect":
        if not isinstance(value, (list, tuple)) or len(value) != 4:
            raise ValueError("expected [x, y, w, h]")
        x, y, w, h = (int(v) for v in value)
        if w <= 0 or h <= 0:
            raise ValueError("width and height must be positive")
        return cls(x, y, w, h)


@dataclass(frozen=True, slots=True)
class WindowInfo:
    hwnd: int
    pid: int
    process: str
    title: str
    rect: Rect
    foreground: bool
    minimized: bool
    elevated: bool


@dataclass(frozen=True, slots=True)
class UiaNode:
    """One control from a fresh UI Automation read.

    ``value`` is always None for a password control. Password values are never
    requested or retained by the UIA adapter.
    """

    runtime_id: tuple[int, ...]
    control_type: int
    role: str
    name: str
    automation_id: str
    class_name: str
    rect: Rect
    enabled: bool
    offscreen: bool
    focusable: bool
    focused: bool
    password: bool
    value: str | None
    patterns: tuple[str, ...] = ()
    toggle_state: int | None = None       # 0 off, 1 on, 2 indeterminate
    selected: bool | None = None
    expand_state: int | None = None       # 0 collapsed, 1 expanded, 2 partial, 3 leaf
    value_readonly: bool | None = None


@dataclass(frozen=True, slots=True)
class UiaRead:
    nodes: tuple[UiaNode, ...]
    complete: bool
    unreadable: int = 0
    scanned: int = 0
    root_name: str = ""
    error: str | None = None


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """Result of one COM call. ``sent`` means the method was entered."""

    sent: bool
    via: str
    error: str | None = None
    uncertain: bool = False


@dataclass(frozen=True, slots=True)
class Node:
    """Compact, model-visible control reference."""

    ref: str
    local_id: int
    runtime_id: tuple[int, ...]
    role: str
    name: str
    value: str | None
    rect: Rect
    enabled: bool
    focused: bool
    password: bool
    actions: tuple[str, ...]
    states: tuple[str, ...]
    depth: int = 0
    # Untruncated, non-secret value used only for exact read-back and change
    # detection. The model sees ``value``; password nodes never set this.
    raw_value: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class View:
    """Mapping from returned-image pixels to physical screen pixels."""

    id: str
    obs_id: str
    origin_x: int
    origin_y: int
    native_w: int
    native_h: int
    image_w: int
    image_h: int
    label: str = "window"

    def to_screen(self, x: int, y: int) -> tuple[int, int]:
        if not (0 <= x < self.image_w and 0 <= y < self.image_h):
            raise ValueError(f"point ({x}, {y}) is outside view {self.id} ({self.image_w}x{self.image_h})")
        sx = self.origin_x + (x * self.native_w) // self.image_w
        sy = self.origin_y + (y * self.native_h) // self.image_h
        return sx, sy

    def to_image(self, screen_x: int, screen_y: int) -> tuple[int, int] | None:
        dx = screen_x - self.origin_x
        dy = screen_y - self.origin_y
        if not (0 <= dx < self.native_w and 0 <= dy < self.native_h):
            return None
        # Centre of the native pixel mapped into the returned image.
        return ((dx * 2 + 1) * self.image_w) // (2 * self.native_w), ((dy * 2 + 1) * self.image_h) // (2 * self.native_h)

    def meta(self) -> dict:
        return {
            "id": self.id,
            "observation": self.obs_id,
            "image_size": [self.image_w, self.image_h],
            "source_px": [self.origin_x, self.origin_y, self.native_w, self.native_h],
            "label": self.label,
        }


@dataclass(slots=True)
class VerdictInfo:
    verdict: str
    claim: list[dict] | None = None
    claim_met: bool | None = None
    evidence: dict = field(default_factory=dict)
    probes: int = 0
    elapsed_ms: int = 0


class HarnessError(Exception):
    """Pre-dispatch refusal or protocol error with a stable code."""

    def __init__(self, code: str, message: str, hint: str | None = None, fresh: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.fresh = fresh

    def as_dict(self) -> dict:
        data: dict = {"ok": False, "error": {"code": self.code, "message": self.message}}
        if self.hint:
            data["error"]["hint"] = self.hint
        if self.fresh is not None:
            data["fresh"] = self.fresh
        return data


def clean_text(value: str | None, limit: int) -> str:
    """Make untrusted UI text single-line, bounded, and safe for JSON clients."""

    if value is None:
        return ""
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch if (ch in "\n\t" or ord(ch) >= 32) else " " for ch in text)
    text = text.strip()
    if len(text) > limit:
        return text[: max(0, limit - 1)] + "…"
    return text
