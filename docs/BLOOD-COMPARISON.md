# BetterComputerUse: Blood (`bcu.exe`) vs Python — Head-to-Head Benchmark Report

Empirical A/B comparison of the native Blood AOT implementation (`blood/bcu.exe`) against the reference Python implementation (`.venv\Scripts\python.exe -m bettercomputeruse.server`) on the exact same Windows host and live native Win32 fixture (`tests/fixtures/win32_window.py`).

## Executive Summary

| Dimension | Blood (`bcu.exe`) | Python (`.venv`) | Advantage (Blood vs Python) |
| --- | ---: | ---: | ---: |
| **Cold-Start + MCP Handshake** (median) | 26.37 ms | 910.07 ms | **34.51x** faster |
| **Raw Backend: UIA Cached Read** (median) | 18.66 ms | 27.62 ms | **1.48x** |
| **Raw Backend: Window Capture** (median) | 8.21 ms | 8.50 ms | **1.04x** |
| **Raw Backend: PNG Encode** (median) | 1.35 ms | 4.11 ms | **3.05x** |
| **MCP `look(image="never")`** (median) | 17.31 ms | 32.96 ms | **1.90x** |
| **3-Step Form Workflow** (1 `batch` vs 3 `act`) | 995.04 ms (1 RT) | 1261.09 ms (3 RTs) | **1.27x** |
| **Idle RAM (Working Set)** | 11.406 MB | 87.195 MB | **7.64x** less (-86.9%) |
| **Peak RAM (Working Set, 15 mixed ops)** | 21.156 MB | 115.492 MB | **5.46x** less (-81.7%) |
| **Runtime Disk Footprint** | 1.29 MB (1 exe, 0 deps) | 115.01 MB (47 pkgs) | **89.36x** smaller (-98.9%) |
| **Smart `look(diff_only)` Payload** | 422.0 B (~105.5 tok) | 1638.0 B (~409.5 tok) | **3.88x** fewer tokens (-74.2%) |
| **Shared Parity & Red-Team Suite** | 14/14 pass (0.0% err) | 14/14 pass (0.0% err) | +9/9 Blood-exclusive tests |

## Test Environment & Run Configuration

| Property | Value |
| --- | --- |
| Run ID | `2c7e146d` |
| Timestamp | `2026-12-26T01:56:50+0100` |
| OS | `Windows-11-10.0.26300-SP0` |
| CPU | `12th Gen Intel(R) Core(TM) i7-1260P` (16 logical processors) |
| System RAM | 15.73 GB |
| Blood Server | `C:\Users\besen\bettercomputerusage\blood\bcu.exe` (`bcu 2.0.0-blood`) |
| Python Server | Python `3.13.15` (`-m bettercomputeruse.server`) |
| Fixture | `tests/fixtures/win32_window.py` (native Win32, Job Object kill-on-close) |
| Samples | Cold-start: 10, Backend: 10, MCP: 10, RAM workload: 15 ops |

## 1. Cold-Start + MCP Handshake Latency

Measures full wall-clock time from process spawn through `initialize`, `notifications/initialized`, `tools/list`, `targets`, and clean EOF shutdown. Alternating starting order each round.

| Implementation | Verified | Median (ms) | p95 (ms) | Mean (ms) | Range (ms) | Speedup |
| --- | :---: | ---: | ---: | ---: | ---: | ---: |
| **Blood (`bcu.exe`)** | 10/10 | 26.37 | 32.05 | 27.31 | 25.04–33.54 | **34.51x** |
| **Python (`-m bettercomputeruse.server`)** | 10/10 | 910.07 | 950.35 | 912.79 | 891.10–972.30 | 1.00x |

### Cold-Start Phase Breakdown (Medians)

| Phase | Blood (ms) | Python (ms) | Speedup |
| --- | ---: | ---: | ---: |
| Spawn -> `initialize` | 16.87 | 710.76 | **42.13x** |
| `tools/list` | 5.12 | 2.58 | **0.50x** |
| `targets` | 1.09 | 12.11 | **11.13x** |
| Clean EOF shutdown | 3.14 | 177.82 | **56.61x** |

## 2. Raw Windows Backend Latency (Same Live HWND)

Direct backend benchmarks executed against the exact same live fixture window (`HWND=18418462`), 1 untimed warmup + 10 rotated rounds each, with Win32 `WM_GETTEXT` ground-truth checks.

| Metric | Blood Median (ms) | Blood p95 (ms) | Blood Range (ms) | Python Median (ms) | Python p95 (ms) | Python Range (ms) | Speedup |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `uia_cached_read` | 18.66 | 21.20 | 16.84–21.45 | 27.62 | 32.57 | 23.06–34.11 | **1.48x** |
| `window_capture` | 8.21 | 9.70 | 7.66–10.28 | 8.50 | 10.20 | 7.41–10.69 | **1.04x** |
| `png_encode` | 1.35 | 1.48 | 1.28–1.50 | 4.11 | 4.27 | 3.98–4.36 | **3.05x** |
| `invoke_to_observed_saved` | 41.97 | 50.52 | 39.07–51.83 | 56.29 | 63.90 | 51.99–68.62 | **1.34x** |
| `value_set_to_readback` | 46.76 | 49.94 | 44.30–50.46 | 58.70 | 61.17 | 55.10–62.57 | **1.25x** |
| `noop_invoke` | 22.52 | 28.37 | 21.22–30.00 | 29.06 | 31.37 | 25.38–31.55 | **1.29x** |

## 3. End-to-End MCP Tool Latency (Live Stdio JSON-RPC)

### Shared MCP Tools & 3-Step Workflow

| Benchmark | Blood Median (ms) | Blood p95 (ms) | Python Median (ms) | Python p95 (ms) | Speedup | Verified (B / P) |
| --- | ---: | ---: | ---: | ---: | ---: | :---: |
| `targets` | 0.52 | 0.89 | 1.66 | 2.19 | **3.20x** | 10/10 / 10/10 |
| `look(image="never")` | 17.31 | 22.34 | 32.96 | 36.69 | **1.90x** | 10/10 / 10/10 |
| `look(image="always")` (PNG+B64) | 36.23 | 38.61 | 43.36 | 47.55 | **1.20x** | 10/10 / 10/10 |
| `act(action="set")` (confirmed) | 328.63 | 338.25 | 408.28 | 415.38 | **1.24x** | 10/10 / 10/10 |
| `act(action="press" Save)` (confirmed) | 324.46 | 331.88 | 403.70 | 417.13 | **1.24x** | 10/10 / 10/10 |
| **3-step form workflow** (`batch` vs 3× `act`) | 995.04 | 1017.17 | 1261.09 | 1279.51 | **1.27x** | 10/10 / 10/10 |

### Blood-Exclusive Smart `look` Modes

| Mode | Verified | Median (ms) | p95 (ms) | Range (ms) |
| --- | :---: | ---: | ---: | ---: |
| `look(filter={role:"Button", actionable_only:true})` | 10/10 | 16.58 | 17.02 | 15.48–17.03 |
| `look(diff_only=true)` (unchanged state) | 10/10 | 16.13 | 18.76 | 14.98–20.18 |
| `look(diff_only=true)` (after state change) | 10/10 | 16.49 | 17.91 | 15.96–18.61 |
| `look(image="always", som=true)` (Set-of-Mark PNG) | 10/10 | 37.83 | 38.43 | 36.44–38.56 |

## 4. RAM / Memory Usage (`GetProcessMemoryInfo`)

Measured via Win32 `PROCESS_MEMORY_COUNTERS_EX` on fresh dedicated server processes: idle right after `initialize` + `targets`, and peak across 15 mixed `look(image="always")` + `act` calls.

| Metric | Blood (MB) | Python (MB) | Reduction Ratio | Savings |
| --- | ---: | ---: | ---: | ---: |
| Idle Working Set | 11.406 | 87.195 | **7.64x** | -86.9% |
| Idle Private Usage | 3.297 | 545.469 | **165.44x** | -99.4% |
| Peak Working Set | 21.156 | 115.492 | **5.46x** | -81.7% |
| Peak Private / Commit | 8.703 | 566.855 | **65.13x** | -98.5% |

## 5. Code Size, Disk Footprint & Dependencies

| Metric | Blood (`blood/`) | Python (`src/bettercomputeruse/` + `.venv`) |
| --- | ---: | ---: |
| Production Source Files | 11 (`*.blood`) | 11 (`*.py`) |
| Production LOC (non-blank / total) | 11,252 / 12,073 | 3,589 / 4,117 |
| Production Source Size | 408.6 KB | 157.9 KB |
| Unit Test Files in `blood/src/` | 6 (1,784 non-blank LOC) | Separate `tests/` directory |
| Runtime Artifact Size | **1.29 MB** (`bcu.exe`, 1 file) | **115.01 MB** (`.venv`, 4,211 files) |
| External Runtime Packages | **0** (Windows OS DLLs only) | **5** direct / **47** installed in `.venv` |
| Disk Footprint Reduction | **89.36x** smaller (-98.9%) | Baseline |

## 6. Agent Ergonomics & Token / Payload Efficiency

Estimated tokens use `UTF-8 JSON payload bytes / 4.0`.

| Scenario | Text Payload (B) | Est. Tokens | Wire Total (B) | Round-Trips | vs Python Baseline |
| --- | ---: | ---: | ---: | :---: | ---: |
| Python `look(image="never")` (full) | 1638.0 | 409.5 | 2146.0 | 1 | Baseline |
| Blood `look(image="never")` (full) | 1638.0 | 409.5 | 2146.0 | 1 | +0.0% |
| Blood `look(filter={Button, actionable})` | 829.0 | 207.2 | 1226.0 | 1 | -49.4% |
| Blood `look(diff_only=true)` (unchanged) | 422.0 | 105.5 | 704.0 | 1 | -74.2% |
| Blood `look(diff_only=true)` (1 change) | 487.0 | 121.8 | 785.0 | 1 | -70.3% |
| Python 3-step workflow (3× `act`) | 2551.5 | 637.9 | 3688.0 | 3 | Baseline |
| Blood 3-step workflow (1× `batch`, compact) | 768.0 | 192.0 | 1313.5 | 1 | -69.9% |

### Feature & Capability Matrix

| Capability | Blood (`bcu.exe`) | Python (`bettercomputeruse`) |
| --- | --- | --- |
| MCP Server Tools | 7 (`targets`, `look`, `act`, `batch`, `clipboard`, `launch`, `shell`) | 3 (`targets`, `look`, `act`) |
| Runtime Distribution | Single native AOT `.exe` (0 external packages) | Python 3.12+ + `.venv` (5 direct / 40+ transitive pkgs) |
| Target Filtering (`targets`) | `process`, `title_contains`, `include_minimized` | All visible windows only |
| Allowlist `BCU_ALLOW_PROCESSES` | Unset=all, empty `""`=deny all, path or basename match | Empty treated same as unset (all); basename only |
| Smart `look` Filtering | `filter={role, name_contains, value_contains, actionable_only, max_nodes}` | Full node tree only |
| Delta Observation (`diff_only`) | `look(diff_only=true)` returns only `added`/`removed`/`changed` | Not supported |
| Set-of-Mark Overlay (`som`) | `look(image='always', som=true)` draws numbered boxes + `som_map` | Not supported |
| Lazy GDI Capture Optimization | Skips `PrintWindow` on `look(never)` & semantic UIA `act` | Captures bitmap on every `_probe` |
| Supported `act` Actions | 10 (`press`, `set`, `click` 1/2/3 + mid, `drag`, `keys`, `type`, `scroll`, `hover`, `wait_for`, `window`) | 6 (`press`, `set`, `click` 1/2 L/R, `drag`, `keys`, `type`) |
| Multi-Step Atomic Batching | `batch` (up to 20 steps, `stop_on_fail`, `compact` delta, 1 round-trip) | Not supported (N sequential MCP round-trips) |
| Clipboard / Launch / Shell Tools | Built-in bounded `clipboard`, `launch` (auto-registers target), `shell` | Not supported |
| Password Redaction & Masking | Value omitted + opaque `(72,72,72)` mask + `image_suppressed` on incomplete UIA | Value omitted + opaque `(72,72,72)` mask + `image_suppressed` on incomplete UIA |
| Watchdog Loop & Oscillation Guard | 2-strike block, `ambiguous` poison, `already` non-clearing, A-B-A-B oscillation | 2-strike block, `ambiguous` poison, `already` non-clearing, A-B-A-B oscillation |
| Pure PNG Encoder | Native Blood zlib/DEFLATE + CRC32 + Adler32 (zero PIL/numpy) | Pillow (`PIL.Image`) + NumPy |

## 7. Correctness & Mistake Rates

Integrated from `C:\Users\besen\bettercomputerusage\artifacts\parity_report.json`.

| Suite | Blood Pass | Blood Mistakes | Python Pass | Python Mistakes |
| --- | :---: | :---: | :---: | :---: |
| Shared Parity & Red-Team (14 tests) | **14/14** | 0 (0.0%) | **14/14** | 0 (0.0%) |
| Blood-Exclusive New Capabilities (9 tests) | **9/9** | 0 (0.0%) | n/a | n/a |

### Per-Test Parity Breakdown

| Test | Blood | Python | Notes |
| --- | :---: | :---: | --- |
| `mcp_initialize_and_list` | PASS | PASS |  |
| `targets_finds_fixture` | PASS | PASS |  |
| `look_nodes_and_password_omission` | PASS | PASS |  |
| `look_image_password_masking` | PASS | PASS |  |
| `act_set_and_readback_confirmed` | PASS | PASS |  |
| `act_set_already_idempotent` | PASS | PASS |  |
| `act_set_password_refused` | PASS | PASS |  |
| `act_press_invoke_confirmed` | PASS | PASS |  |
| `act_press_toggle_checkbox` | PASS | PASS |  |
| `act_press_appears_already_still_dispatches` | PASS | PASS |  |
| `act_noop_watchdog_loop_blocked` | PASS | PASS |  |
| `act_forbidden_chords_rejected` | PASS | PASS |  |
| `act_stale_ref_returns_fresh` | PASS | PASS |  |
| `look_zoom_and_click_tk` | PASS | PASS |  |

### Blood-Exclusive Capability Tests

| Test | Blood | Notes |
| --- | :---: | --- |
| `look_filter_actionable` | PASS |  |
| `look_diff_only` | PASS |  |
| `look_som_overlay` | PASS |  |
| `act_wait_for_delayed` | PASS |  |
| `act_window_move_resize` | PASS |  |
| `batch_multi_step_form` | PASS |  |
| `clipboard_roundtrip` | PASS |  |
| `shell_bounded_exec` | PASS |  |
| `launch_and_register` | PASS |  |

## Methodology & Honest Caveats

- **Same machine, same live fixture:** Every Blood and Python test ran against the exact same native Win32 fixture (`tests/fixtures/win32_window.py`, 12 UIA nodes, 660×520 window) with Job Object kill-on-close cleanup.
- **Interleaved ordering:** Cold-start and MCP tool benchmarks alternated starting implementation every round (B/P, P/B, ...) and raw backend benchmarks rotated metric order every round to cancel out OS scheduler and cache drift.
- **Ground-truth gated:** Action benchmarks verified actual Win32 control state via cross-process `WM_GETTEXT` and `BM_GETCHECK`, and image benchmarks verified PNG signatures (`\x89PNG`) and non-uniform pixels.
- **Why Blood wins where it wins:**
  - *Cold-start & RAM:* Blood compiles ahead-of-time to native machine code via LLVM with zero interpreter startup, zero module import cascade (`comtypes`, `PIL`, `numpy`, `mcp`, `pydantic`, `anyio`), and zero GC heap overhead.
  - *MCP `look(never)` & semantic `act`:* Blood skips expensive GDI `PrintWindow` bitmap capture when no image is requested or needed, whereas Python captures a full window bitmap inside every `_probe`. Both preserve the full 250 ms confirmation settle dwell.
  - *Multi-step workflows & token usage:* Blood's `batch` collapses 3 sequential JSON-RPC round-trips into 1 call with a compact delta; `filter` and `diff_only` avoid re-sending unchanged accessibility trees.
- **Honest limits:**
  - OS-kernel-bound calls (`PrintWindow`, cross-process UIA COM IPC) have a floor set by Windows DWM/UIAutomationCore regardless of implementation language.
  - Single Windows host and a small 12-node native Win32 fixture; larger Electron/Chromium UIA trees or high-DPI 4K windows will scale differently.
  - Estimated token counts use the `UTF-8 bytes / 4` heuristic rather than a specific model's BPE tokenizer.
