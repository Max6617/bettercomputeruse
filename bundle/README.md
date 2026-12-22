# Better computer use

Better computer use is a configuration-only DeepSeek Harness (DSH) bundle. It connects DSH to a local, portable stdio MCP server that provides accessibility-first control of Windows desktop windows. This package supplies the DSH configuration, locale metadata, icon, and this README.

## What it adds

Run `uv run python tools/configure_bundle.py` from the repository root before installing this directory. The script substitutes your checkout path into the portable `cordis.patch.example.yml` and writes the gitignored local `cordis.patch.yml`.

When enabled, the generated bundle inserts one `@deepseek-ai/dsh-mcp-client` row. It starts the server as:

```text
<repo-root>\.venv\Scripts\python.exe -m bettercomputeruse.server
```

from `<repo-root>` and registers three model tools:

- `mcp__bettercomputeruse__targets`
- `mcp__bettercomputeruse__look`
- `mcp__bettercomputeruse__act`

The bundle has no npm dependencies or install scripts.

## How to invoke it

With the bundle installed and enabled, call the namespaced tools like any other DSH tools. Turning the bundle off withdraws all three tools.

## Tools and workflow

`mcp__bettercomputeruse__targets` lists visible standard-user windows and represents each one as an opaque target token. Use a token to select a window for inspection.

`mcp__bettercomputeruse__look` returns a compact accessibility view of a selected window. On demand, it can optionally return a masked screenshot or a zoom. Accessibility output is the primary view; request images only when visual detail is needed.

`mcp__bettercomputeruse__act` performs one semantic or visual action and returns an evidence-backed verdict. The verdict describes the observed outcome and its supporting evidence; it does not assume that a requested action succeeded. `act` includes stale-reference handling and loop protection. A ref can stop identifying the same target after the interface changes, and repeated ineffective actions are guarded against.

A typical workflow:

1. Call `targets` and choose a visible window's target token.
2. Call `look` for that window to get its compact accessibility view. Request a masked screenshot or zoom only if you need one.
3. Call `act` once for one action on a target identified by the current view.
4. Read the verdict. Before another action, call `look` again to confirm the new state.
5. If a ref is stale or loop protection intervenes, inspect again and reassess before continuing, or stop. Do not blindly replay the same call.

## Safety and limits

- The controller is accessibility-first and targets Windows desktop windows. `targets` is limited to visible standard-user windows.
- The server adds no per-app consent prompts. Normal DSH tool policy governs calls.
- Foreground and activation are opt-in. They require an explicit per-call option or flag; they are not automatic.
- Images are on demand. `look` uses a compact accessibility view by default and returns a masked screenshot or zoom only when requested.
- `act` handles one action per call and returns a verdict with evidence. Use fresh inspection after a state change rather than reusing old refs.
- The server communicates with DSH locally over stdio. It is a local MCP server; no data leaves the machine through it.

## Coexistence with built-in tools

Better computer use adds its own MCP namespace. It does not replace, wrap, or modify DSH's built-in computer-use (`cua`) tools. Those tools remain available under their own names and normal DSH policy. Turning this bundle off withdraws all three `mcp__bettercomputeruse__*` tools and leaves the built-in tools untouched.
