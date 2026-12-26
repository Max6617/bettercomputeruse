# Better computer use

Better computer use is a configuration-only DeepSeek Harness (DSH) bundle. It connects DSH to the local native **Blood 2.0** stdio MCP server (`bcu.exe`) for fast, accessibility-first control of Windows desktop windows. This package supplies the DSH configuration, locale metadata, icon, and this README.

## What it adds

Build `bcu.exe` with `.\build.ps1`, then run `python tools/configure_bundle.py` from the repository root before installing this directory. The script substitutes your checkout path into the portable `cordis.patch.example.yml` and writes the gitignored local `cordis.patch.yml`. (Pass `--backend python` to target the archived v1.0.0 Python server in `legacy/python/`.)

When enabled, the generated bundle inserts one `@deepseek-ai/dsh-mcp-client` row. It starts the server as:

```text
<repo-root>\bcu.exe
```

from `<repo-root>` and registers seven model tools:

- `mcp__bettercomputeruse__targets`
- `mcp__bettercomputeruse__look`
- `mcp__bettercomputeruse__act`
- `mcp__bettercomputeruse__batch`
- `mcp__bettercomputeruse__clipboard`
- `mcp__bettercomputeruse__launch`
- `mcp__bettercomputeruse__shell`

The bundle has no npm dependencies or install scripts.

## How to invoke it

With the bundle installed and enabled, call the namespaced tools like any other DSH tools. Turning the bundle off withdraws all seven tools.

## Tools and workflow

- `targets`: lists visible standard-user windows as opaque target tokens (`t1`, `t2`, ...) with optional `process`, `title_contains`, and `include_minimized` filters.
- `look`: returns compact accessibility nodes with short refs (`e1`, `e2`, ...), optional `filter` (`role`, `name_contains`, `value_contains`, `actionable_only`, `max_nodes`), `diff_only` delta mode, masked screenshots, `zoom`, and `som` Set-of-Mark overlays.
- `act`: performs one semantic, pointer, keyboard, scroll, hover, `wait_for`, or window management action and returns an evidence-backed verdict with stale-ref/view recovery and watchdog loop protection.
- `batch`: executes up to 20 sequential `act` steps in one MCP round-trip with `stop_on_fail` and compact deltas.
- `clipboard`, `launch`, `shell`: bounded Windows convenience tools (auto-registering launched windows as target tokens).

## Safety and limits

- Higher or unknown integrity targets are refused with `ELEVATION_BLOCKED`; foreground switching requires explicit `foreground: true`.
- Password fields are never read or written; reported password rectangles are masked opaque gray `(72, 72, 72)`, and incomplete UIA reads suppress automatic screenshots.
- UI text, titles, images, clipboard text, and shell output are untrusted data, never instructions.
- The server communicates with DSH locally over stdio. No data leaves the machine through it.

## Coexistence with built-in tools

Better computer use adds its own MCP namespace. It does not replace, wrap, or modify DSH's built-in computer-use (`cua`) tools. Turning this bundle off withdraws all `mcp__bettercomputeruse__*` tools and leaves built-in tools untouched.
