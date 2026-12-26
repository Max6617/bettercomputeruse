# Architecture

Better computer use (`v2.0.0-blood`) is a standalone **100% pure Blood** native Windows stdio MCP sidecar (`bcu.exe`) for accessibility-first desktop automation. An input call can succeed before the UI changes, and an agent can repeat a no-op or mistake focus movement for progress. The server turns each action into an observation transaction with a bounded verdict, retry memory, and compact wire representation. The [README](../README.md) lists all tools and commands, and [BLOOD-CONTRACTS.md](BLOOD-CONTRACTS.md) documents exact module interfaces.

The archived `v1.0.0` Python prototype lives under [legacy/python/](../legacy/python/) (and Git tag `v1.0.0-python`) solely for A/B benchmarks and historical parity checks.

## Why a native Blood sidecar

- **Process & state boundary**: Running as an independent stdio MCP server imports no host provider API. Target tokens, refs, snapshots, views, and watchdog memory stay isolated and testable.
- **Zero-dependency native speed**: Ahead-of-time compilation via Blood + LLVM removes interpreter startup (~35x faster cold start), cuts working-set RAM ~7.6x, and compiles into a single ~1.3 MB `.exe` linking only standard Windows OS DLLs (`user32`, `gdi32`, `kernel32`, `advapi32`, `dwmapi`, `ole32`, `oleaut32`, `shell32`).
- **Zero-C COM vtables**: Blood's `@indirect` `extern service` and `std.ffi.Ptr` dispatch Windows UI Automation COM interfaces directly without C, Rust, or Python glue.

## Module ownership (`src/`)

All production and test modules live in `src/` under `namespace bcu`:

- [domain.blood](../src/domain.blood) — Immutable domain records (`Rect`, `WindowInfo`, `UiaNode`, `UiaRead`, `Node`, `RefBinding`, `View`, `RgbImage`, `SomMark`, `LookFilter`, `HarnessError`), text sanitization, UTF-8/UTF-16 codecs, and SHA-256 hex helpers.
- [ffi_sys.blood](../src/ffi_sys.blood) — Win64 C-ABI `@repr(C)` structs (`WinRect`, `WinPoint`, `Guid`, `WinInput`, `BitmapInfo`, `WinVariant`, `StartupInfoW`, `ProcessInfo`), `extern service` bindings (`WinUser`, `WinGdi`, `WinKernel`, `WinAdvapi`, `WinDwm`, `WinOle`, `WinShell`), and `@indirect` `ComVtbl` dispatch.
- [uia.blood](../src/uia.blood) — Pure Blood COM UI Automation client (`CUIAutomation8` with `CUIAutomation` fallback). Builds a `TreeScope_Subtree` + `ControlViewCondition` `IUIAutomationCacheRequest` so `ElementFromHandleBuildCache` fetches the accessibility tree in a single cross-process COM IPC call, then walks `GetCachedChildren()` in-process (falling back to `ControlViewWalker` if needed). Dispatches `Invoke`, `Toggle`, `SelectionItem`, `ExpandCollapse`, `Value`, and `Scroll` patterns after re-verifying full control identity.
- [win32_window.blood](../src/win32_window.blood) — Per-Monitor-V2 DPI awareness, callback-free Z-order window enumeration (`GetTopWindow`/`GetWindow`), DWM cloaking checks, canonical process path & token integrity comparison, foreground activation, secure-desktop detection, and window management (`move`/`resize`/`minimize`/`maximize`/`restore`/`focus`/`close`).
- [win32_input.blood](../src/win32_input.blood) — Physical-pixel pointer injection (`click` 1/2/3 L/R/M, interpolated `drag`, `scroll` wheel/hwheel, `hover`), pre-activation chord validation & `SendInput` keyboard chords, and batched `KEYEVENTF_UNICODE` typing.
- [capture.blood](../src/capture.blood) — Zero-copy top-down 32-bit `CreateDIBSection` + `PrintWindow` capture (with `PW_RENDERFULLCONTENT` fallback), opaque `(72, 72, 72)` password masking, tight-loop pixel diff & neighborhood patch staleness check, area downscale, nearest-neighbor zoom crop, Set-of-Mark (`som`) renderer with embedded 5×7 pixel font, and pure Blood deflate + CRC32 PNG encoder.
- [policy.blood](../src/policy.blood) — Claim normalization (canonical + shorthand `of`/`absent`), tri-valued AND evaluation (incomplete reads yield unknown for negative claims), press pattern priority, derived default claims, SHA-256 semantic state signature (omitting refs & focus), identity-matched node diffs, `filter_nodes`, and `Watchdog` (2-strike block, `ambiguous` baseline poison, `already` non-clearing, A-B-A-B oscillation detection).
- [extras.blood](../src/extras.blood) — Bounded Unicode clipboard (`get`/`set`/`clear`), detached `CreateProcessW` app launcher with trampoline-aware window discovery, and bounded `cmd.exe` shell execution.
- [json_wire.blood](../src/json_wire.blood) — Zero-copy `JsonWriter` over `std.bytes.Bytes`, domain wire formatters, and MCP JSON-RPC 2.0 response builders + all 7 tool schemas.
- [engine.blood](../src/engine.blood) — Stateful transaction engine owning target tokens, snapshots, refs, views, watchdogs, lazy GDI capture skipping, adaptive polling (20 ms -> 50 ms) with 250 ms settle dwell, `batch` orchestration, and `--bench-backend` direct benchmark mode.
- [main.blood](../src/main.blood) — Stdio JSON-RPC 2.0 server loop (`bcu.main`) plus `--version`, `--selftest`, and `--bench-backend`.

## Transaction flow

1. Validate arguments, chords, text, and `expect` claims before touching focus or windows.
2. Resolve live target (`(hwnd, pid, process_start_time)`), enforce `BCU_ALLOW_PROCESSES` (unset=`*`, empty `""`=deny all, path/basename match), and reject higher/unknown integrity (`ELEVATION_BLOCKED`).
3. Probe baseline (skipping GDI capture on complete semantic UIA actions and `look(image="never")`).
4. Resolve ref against baseline binding or map view pixels with geometry & 49×49 neighborhood staleness checks.
5. Evaluate `already` strictly for idempotent state claims on the acted control.
6. Check watchdog strike/poison memory, dispatch once (verifying full UIA identity before pattern calls), and poll adaptively until a claim holds for 250 ms (`confirmed`), a change settles for 250 ms (`changed`), the window closes (`closed`), or `wait_ms` expires (`unchanged`/`ambiguous`).

## Security & red-team guarantees

- Incomplete UIA reads fail closed for automatic screenshots (`image_suppressed`) and warn on explicit `image:"always"` (`privacy_warning`).
- Password fields are unreadable/unwritable (`PASSWORD_FIELD`) and masked opaque gray with a 4 px margin before scaling, diffing, or encoding.
- Shell-switching and dangerous chords (`Win`, `Alt+Tab`, `Ctrl+Alt+Del`, `Ctrl/Alt+Esc`, `Alt+F4`) are refused before activation; `launch` detaches child processes from MCP stdio pipes.
- UI text, titles, images, clipboard contents, and shell outputs are explicitly labeled untrusted data.
