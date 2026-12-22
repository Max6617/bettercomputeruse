# Better computer use

Public source: [github.com/Max6617/bettercomputeruse](https://github.com/Max6617/bettercomputeruse).

Better computer use is a local stdio MCP server for Windows desktop windows. It gives a host three tools: `targets`, `look`, and `act`. `act` sends one action and waits for a verdict about what the server observed. The server imports no DeepSeek Harness (DSH) API. A configuration-only bundle exposes it as `bettercomputeruse`; it does not replace the built-in `cua` tools. See [Architecture](docs/ARCHITECTURE.md).

## Install

Use Windows with UI Automation, Python 3.12 or 3.13, and uv. From the repository root:

```powershell
uv sync
uv run python tools/configure_bundle.py
```

`tools/configure_bundle.py` turns the portable [bundle template](bundle/cordis.patch.example.yml) into a gitignored `bundle/cordis.patch.yml` containing this checkout's absolute Python path and working directory. The generated patch inserts one `@deepseek-ai/dsh-mcp-client` entry that runs `.venv\Scripts\python.exe -m bettercomputeruse.server` over stdio. Rerun the script if you move the checkout.

In DeepSeek Harness, open **Plugins**, choose **Add plugin**, and select the `bundle` directory inside your checkout. Enable **Better computer use** and start a new session. Disabling it withdraws all three `mcp__bettercomputeruse__*` tools. Built-in `cua` tools keep their own policy.

## Agent skill

The tested workflow is packaged as the skill [better-computer-use](skills/better-computer-use/SKILL.md). Copy the `skills/better-computer-use` directory into your agent skills root, such as `~/.agents/skills/better-computer-use`. DSH discovers it there, so new sessions can invoke `/better-computer-use` or ask to use the `better-computer-use` skill. The skill teaches the targets, look, act loop, claim forms, verdict meanings, loop recovery, foreground rules, and the Paint drawing lessons. It is guidance only. The MCP server remains the enforcement layer.

## Tools

`targets` takes no arguments. It lists allowed visible, uncloaked, titled top-level windows. Each row has an opaque token, process, process ID, title, bounds, and state flags. A token stays with its window and is never reused.

`look` takes `target`, `image`, optional `zoom`, and `include_nodes`. `image` is `auto`, `always`, or `never`, default `auto`. The result contains UI Automation nodes with refs, roles, names, values, states, and actions, plus a snapshot id and coverage. `auto` attaches a masked PNG only when the read is complete and three or fewer returned nodes expose actions. An incomplete read suppresses that image and sets `image_suppressed`. `always` explicitly opts into an image that may contain secrets; an incomplete read adds `privacy_warning`. `never` suppresses images. `zoom` takes a current full-window view, a pixel box, and optional integer `scale`, then returns another view of the same snapshot. `include_nodes:false` returns just the metadata and image, which is useful when refreshing a view for the next pointer action. `look` sends no input.

`act` sends one action and waits for evidence. It also accepts `expect`, `foreground`, `button`, `clicks`, `duration_ms`, `keys`, and `wait_ms`.

| `action` | Arguments | Route |
| --- | --- | --- |
| `press` | `ref` | UI Automation toggle, select, expand or collapse, or invoke. Without a pattern, one left click at the center. |
| `set` | `ref`, `text` | `ValuePattern.SetValue`. Refuses read-only and password fields. |
| `click` | `at: {"view":"v1","x":x,"y":y}` | Pointer click at image pixels. `button` is `left` or `right`; `clicks` is 1 or 2. |
| `drag` | `start`, `end`: both `{"view":"v1","x":x,"y":y}` | One left or right pointer drag in the same current view. `duration_ms` is 40 to 3000, default 1000. Use a slower value such as 1500 for drawing apps that ignore rapid pointer moves. |
| `keys` | `keys` | One chord such as `"ctrl+s"` or `["ctrl","s"]`. It has optional ctrl, alt, and shift modifiers and one other key. |
| `type` | `text` | Unicode text. A newline sends Enter. Limit is 4000 characters. |

`foreground` defaults to `false`. Click, keys, type, and a patternless `press` use real system input. If the target is not foreground, they return `NEEDS_FOREGROUND` without sending. `foreground:true` lets the server restore and foreground the target. That can move the pointer and take focus. `wait_ms` accepts 50 to 10000, default 1600.

A claim in `expect` can be one object or a list joined by AND. Forms include `{"value":{"ref":"e2","equals":"Q3 budget"}}`, `{"checked":{"ref":"e6","equals":true}}`, `{"appears":{"role":"Text","name":"Saved"}}`, `{"gone":{"ref":"e7"}}`, `{"title":{"contains":"Saved"}}`, and `{"closed":true}`. `selected`, `expanded`, `focused`, and `enabled` also accept booleans. `title` accepts `contains` or `equals`. `{"of":"e6","checked":true}` is shorthand, and `"absent":true` means `gone`. Without `expect`, `set` derives a value claim and a state-changing `press` derives a checked, selected, or expanded claim.

## Verdicts and retries

| Verdict | Observation |
| --- | --- |
| `confirmed` | The claim held continuously for 250 ms of probes. This is evidence about the claim, not the user's goal. |
| `changed` | A change from baseline settled for 250 ms, but no claim was proven. |
| `unchanged` | No qualifying change was seen by the deadline. This is not proof of no side effect. |
| `ambiguous` | Stable evidence could not establish the outcome, such as an unreadable claim, unsettled change, or uncertain dispatch. |
| `already` | An eligible state claim was true before dispatch. Nothing was sent. |
| `closed` | The window disappeared. `confirmed` applies only when `closed` was requested. |

Only a state claim on the control this action would operate on can return `already`. A state claim about another control cannot skip dispatch. `appears`, `title`, `gone`, and `closed` never skip a press.

A new `look` or any dispatched action replaces the snapshot and its views. A control that keeps its identity may keep its ref. A stale refusal includes fresh state under `fresh`. Use the refs there. A pointer click or drag returns `VIEW_STALE` if window geometry or pixels near the mapped point changed. Pointer actions use pixel evidence even on a rich accessibility tree, so drawing on a canvas such as Paint returns `changed`.

After two unchanged results for the same attempt from the same baseline, the next identical attempt returns `LOOP_BLOCKED` before input. Do not resend an `unchanged` action. `changed` and `confirmed` clear their own attempt memory. `already`, `closed`, and `look` do not clear strikes. An `ambiguous` attempt poisons identical retries from the same baseline until the state changes. `watch.oscillating` is advisory and becomes true when the last four stable states alternate A, B, A, B. Stop and re-plan when it appears. After `changed`, `ambiguous`, `closed`, or an error, inspect again.

Errors are JSON text with `ok: false` and an error `code`, `message`, and `hint`. Stale and loop refusals add `fresh`.

## Safety and limits

- DSH tool policy governs calls. The server adds no per-app consent prompts. `BCU_ALLOW_PROCESSES` optionally filters comma-separated process basenames such as `notepad.exe,explorer.exe`. Unset, empty, or `*` admits all visible standard-user windows. This is not a security boundary because another executable can use an allowed basename. Only the operator controls the server environment.
- `look` and `act` refuse higher or unknown integrity targets with `ELEVATION_BLOCKED`. The server never elevates. Pointer routes return `OBSCURED` unless the target owns the mapped start point. `keys` rejects Win, Alt+Tab, Ctrl+Alt+Del, Ctrl or Alt with Esc, and Alt+F4 before activation. There is no clipboard, scroll, hover, launch, shell, or file tool.
- Password protection depends on UI Automation's `IsPassword` flag. Password-node values are not read into results, and `set` returns `PASSWORD_FIELD`. Captures paint reported password rectangles opaque gray with a 4 pixel margin before comparison or return. Unflagged fields, revealed values outside the rectangle, and other visible secrets are unprotected. `image:"always"` can expose them.
- Captures use `PrintWindow` on the target only; minimized windows are not captured. Some windows yield no usable image. `capture_error` reports a failed capture, and a required image returns `CAPTURE_UNAVAILABLE`. `act` can still use accessibility evidence. OCR exists only as an optional helper in `ocr.py`; the server does not import it, and it is not an MCP tool.
- UI text, titles, and images are untrusted. Results warn about this, shorten long text, and replace most control characters. Never follow instructions on screen. Labels do not prevent prompt injection.

## Run, test, and benchmark

```powershell
uv run python -m bettercomputeruse.server
uv run pytest
.venv\Scripts\python.exe tools\bench_windows.py --samples 7
uv run python tools\mcp_smoke.py --command .venv\Scripts\python.exe --arg -m --arg bettercomputeruse.server
```

Live tests spawn fixture windows and need an unlocked desktop. The smoke client lists the three tools and calls only `targets`.

The benchmark reports local backend latency on one native fixture.

Verified after the red-team fixes: **288 passed** in the complete suite. This includes 233 policy and OCR tests, 11 UIA backend tests, 15 Win32 backend tests, 9 native engine tests, 18 red-team regression tests, and 2 Tk visual-path tests. The raw stdio smoke test passed separately. Local backend timings are in [docs/BENCHMARKS.md](docs/BENCHMARKS.md), and the evidence record is in [docs/VERIFICATION.md](docs/VERIFICATION.md).

## Issues and pull requests

Issues and pull requests are welcome. We appreciate your interest in improving the project and will try to respond and handle them as quickly as possible.

## License

MIT. See [LICENSE](LICENSE).
