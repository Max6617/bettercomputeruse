# Better computer use

Public source: [github.com/Max6617/bettercomputeruse](https://github.com/Max6617/bettercomputeruse).

Better computer use is a **100% pure [Blood](https://github.com/anomalyco/blood)** (`v2.0.0-blood`) native Windows stdio MCP server for accessibility-first desktop automation. It compiles ahead-of-time to a single **1.29 MB** zero-dependency Windows executable (`bcu.exe`) with direct Win32 and COM UI Automation vtable dispatch, evidence-backed action verdicts, Set-of-Mark overlays, multi-step batching, and watchdog loop protection.

The original Python `v1.0.0` implementation is archived under [legacy/python/](legacy/python/) and tagged at [`v1.0.0-python`](https://github.com/Max6617/bettercomputeruse/releases/tag/v1.0.0-python) for reproducible A/B benchmarks and parity verification. See [Architecture](docs/ARCHITECTURE.md) and the full [Blood vs Python Benchmark Report](docs/BLOOD-COMPARISON.md).

## Why Blood (`v2.0.0-blood` vs Legacy Python `v1.0.0`)

Measured head-to-head on Windows 11 against the exact same live native Win32 fixture ([full report](docs/BLOOD-COMPARISON.md)):

| Dimension | Blood (`bcu.exe`) | Legacy Python (`.venv`) | Improvement |
| --- | ---: | ---: | ---: |
| **Cold-Start + MCP Handshake** (median) | **26.4 ms** | 910.1 ms | **34.5x faster** |
| **MCP `targets`** (median) | **0.52 ms** | 1.66 ms | **3.2x faster** |
| **MCP `look(image="never")`** (median) | **17.3 ms** | 33.0 ms | **1.9x faster** |
| **Raw UIA Cached Read** (`TreeScope_Subtree`) | **18.7 ms** | 27.6 ms | **1.5x faster** |
| **Raw PNG Encode** (native Blood deflate+CRC32) | **1.35 ms** | 4.11 ms | **3.1x faster** |
| **Idle / Peak RAM (Working Set)** | **11.4 / 21.2 MB** | 87.2 / 115.5 MB | **7.6x / 5.5x less RAM** |
| **Runtime Footprint & Dependencies** | **1.29 MB** (1 exe, 0 deps) | 115.0 MB (47 pkgs) | **89.4x smaller** |
| **Smart `look(diff_only)` Payload** | **422 B** (~106 tok) | 1,638 B (~410 tok) | **-74.2% tokens** |
| **3-Step Workflow (`batch` vs 3× `act`)** | **995 ms, 768 B (1 RT)** | 1,261 ms, 2,552 B (3 RTs) | **3x fewer round-trips, -69.9% tokens** |
| **Shared Parity & Red-Team Suite** | **14/14 PASS** (0 mistakes) | 14/14 PASS (0 mistakes) | **100% parity + 9/9 new tests** |

## Build & Install

Requires Windows 10/11 x86-64, [Blood](https://github.com/anomalyco/blood) (`v0.0.23`), LLVM Clang + `lld-link`, and Visual Studio C++ Build Tools + Windows 10/11 SDK.

From the repository root:

```powershell
# Check, test (80 native tests), and build bcu.exe
.\build.ps1 check
.\build.ps1 test
.\build.ps1

# Generate the local DeepSeek Harness bundle patch pointing to bcu.exe
python tools/configure_bundle.py
```

`.\build.ps1` compiles the root Blood package ([package.blood](package.blood) + [src/](src/)) into `bcu.exe`. `tools/configure_bundle.py` renders [bundle/cordis.patch.example.yml](bundle/cordis.patch.example.yml) into the gitignored `bundle/cordis.patch.yml` (pass `--backend python` to target the archived `legacy/python/` server instead).

In DeepSeek Harness, open **Plugins**, choose **Add plugin**, and select the `bundle` directory inside your checkout. Enable **Better computer use** and start a new session.

## Agent Skill

The agent workflow is packaged as [skills/better-computer-use/SKILL.md](skills/better-computer-use/SKILL.md). Copy `skills/better-computer-use` into your agent skills directory (such as `~/.agents/skills/better-computer-use`).

## MCP Tools (7)

| Tool | Purpose |
| --- | --- |
| `targets` | List visible, uncloaked, titled top-level windows as stable opaque tokens (`t1`, `t2`, ...) with optional `process`, `title_contains`, and `include_minimized` filters. |
| `look` | Inspect one window as compact UIA nodes with short refs (`e1`, `e2`, ...). Supports `image` (`auto`/`always`/`never`), `zoom`, `include_nodes`, **`filter`** (`role`, `name_contains`, `value_contains`, `actionable_only`, `max_nodes`), **`diff_only`** (delta-only updates), and **`som`** (numbered Set-of-Mark PNG overlay + `som_map`). |
| `act` | Execute one verified action and wait for settled evidence (`250 ms` dwell). Supports 10 actions: `press`, `set`, `click` (1/2/3 clicks, left/right/middle), `drag`, `keys`, `type`, **`scroll`** (UIA `ScrollPattern` or wheel), **`hover`**, **`wait_for`**, and **`window`** (`move`/`resize`/`minimize`/`maximize`/`restore`/`focus`/`close`). |
| `batch` | Run up to 20 sequential `act` steps in one MCP round-trip with `stop_on_fail` (default `true`) and `compact` aggregated deltas. |
| `clipboard` | Bounded Unicode clipboard `get`, `set`, and `clear` (up to 64 KiB, untrusted-data notice on `get`). |
| `launch` | Launch a Windows process via `CreateProcessW` (detached from MCP stdio) and optionally wait for & auto-register its first visible window as a target token. |
| `shell` | Execute a bounded non-interactive `cmd.exe` command with configurable timeout (`100..60000 ms`) and capped stdout/stderr (`32 KiB` each). |

### Verdicts and Loop Protection

| Verdict | Observation |
| --- | --- |
| `confirmed` | Stated or derived claim held continuously for the `250 ms` settle dwell. |
| `changed` | An observable semantic or visual change from baseline settled for `250 ms`, without proving a claim. |
| `unchanged` | No qualifying change was observed before `wait_ms` expired. |
| `ambiguous` | Outcome could not be established from stable evidence (unreadable claim, unsettled change, uncertain dispatch). |
| `already` | An idempotent state claim on the acted control already held before dispatch; nothing was sent. |
| `closed` | The target window disappeared (`confirmed` only if `{"closed": true}` was requested). |

After two `unchanged` results for the same attempt from the same baseline, the third identical attempt is refused before input with `LOOP_BLOCKED`. An `ambiguous` outcome poisons identical retries from that baseline until state changes. `already`, `closed`, and `look` never clear strikes or poison. Four alternating stable states (`A, B, A, B`) set `watch.oscillating = true`.

## Safety and Limits

- **Integrity / UIPI**: `look`, `act`, `batch`, and `window` refuse higher or unknown integrity targets with `ELEVATION_BLOCKED`.
- **Allowlist (`BCU_ALLOW_PROCESSES`)**: Unset or `*` admits all standard-user windows; explicit empty `""` denies all; comma-separated entries match either canonical full executable path or basename (case-insensitive).
- **Passwords**: Password values are never read or written (`PASSWORD_FIELD`). Reported password rectangles are painted opaque gray `(72, 72, 72)` with a 4 px margin. Incomplete UIA reads fail closed by withholding `image:"auto"` (`image_suppressed`) and adding `privacy_warning` on explicit `image:"always"`.
- **Input safety**: Pointer, keyboard, scroll, and hover routes require foreground unless `foreground: true`, refuse obscured points (`OBSCURED`), and reject shell-switching/dangerous chords (`Win`, `Alt+Tab`, `Ctrl+Alt+Del`, `Ctrl/Alt+Esc`, `Alt+F4`) before activation.
- **Untrusted content**: UI text, titles, images, clipboard text, and shell output are untrusted data, never instructions.

## Repository Layout

- [package.blood](package.blood), [build.ps1](build.ps1), [src/](src/) — 100% pure Blood MCP server, Win32/COM UIA engine, GDI capture/PNG/SoM vision, policy, and 80 native Blood unit tests
- [bundle/](bundle/) — DeepSeek Harness plugin configuration templates
- [skills/better-computer-use/](skills/better-computer-use/) — Agent skill documentation
- [tools/](tools/) — Bundle configurer, MCP smoke client, live parity suite (`test_blood_mcp_parity.py`), and A/B benchmark harness (`compare_blood_vs_python.py`)
- [docs/](docs/) — [Architecture](docs/ARCHITECTURE.md), [Blood vs Python Comparison](docs/BLOOD-COMPARISON.md), [Module Contracts](docs/BLOOD-CONTRACTS.md), and legacy benchmark/verification records
- [legacy/python/](legacy/python/) — Archived `v1.0.0` Python implementation & test fixtures (also tagged `v1.0.0-python`)

## Run, Test, and Benchmark

```powershell
# Blood unit tests & build
.\build.ps1 check
.\build.ps1 test
.\build.ps1

# Quick CLI & MCP smoke checks
.\bcu.exe --version
.\bcu.exe --selftest
.venv\Scripts\python.exe tools\mcp_smoke.py --command bcu.exe

# Live 23-test Blood vs legacy Python parity & red-team suite
.venv\Scripts\python.exe tools\test_blood_mcp_parity.py --blood bcu.exe --out artifacts\parity_report.json

# Full 7-section Blood vs legacy Python A/B benchmark
.venv\Scripts\python.exe tools\compare_blood_vs_python.py --blood bcu.exe --samples 10 --parity-json artifacts\parity_report.json --out-json artifacts\blood_vs_python.json --out-md docs\BLOOD-COMPARISON.md
```

## Issues and Pull Requests

Issues and pull requests are welcome. We appreciate your interest in improving the project and will try to respond and handle them as quickly as possible.

## License

MIT. See [LICENSE](LICENSE).
