# Windows backend latency benchmark

**Verdict.** No comparison verdict. This page records absolute latency for five Windows backend metrics on one host and one native fixture. The run makes no speed, regression, or general performance claim, and it does not measure end-to-end task accuracy.

## Run

Run from the repository root:

```
.venv\Scripts\python.exe tools\bench_windows.py
```

| Fact | Value |
| --- | --- |
| Date | 2026-12-17 (Europe/Vienna) |
| Run ID | `b464d377` |
| Exit code | 0 |
| Samples | 7 timed samples per metric, 1 untimed warmup per metric |
| Order | The metric order rotates each round. Round 1 starts at metric index 0, round 2 at index 1, and so on. |
| Poll timeout | 2.0 s per observed-state wait |
| Fixture timeout | 240 s for the fixture's own lifetime timer |
| Module wait bound | 480 s maximum (`--wait-modules` default). All modules were present, so the wait returned at once. |
| UIA call bounds | `read_window` 5.0 s and `dispatch` 10.0 s (source defaults; neither bound was reached in this run) |
| Optional engine section | Not run. `--engine` was not passed. |
| Host | Windows 11 Home, version 10.0.26300; platform string `Windows-11-10.0.26300-SP0` |
| CPU | 12th Gen Intel Core i7-1260P, 16 logical processors |
| Python | 3.13.15 from `.venv` |
| Fixture | [tests/fixtures/win32_window.py](../tests/fixtures/win32_window.py) in native mode |
| Host load sample | `Win32_Processor.LoadPercentage` read 1% before the run and 6% after it |

The harness reported all five warmup calls as `ok`. No backend script change was needed. The run used [tools/bench_windows.py](../tools/bench_windows.py) as it stands.

## What is measured

The harness calls the shipped backends directly in one Python process. It uses one `UIAEngine` COM worker and runs every sample in sequence. Each time starts before the call it names and stops with `time.perf_counter()` when that call, or the polling loop where noted, returns. Ground-truth checks run after the stop point and are not part of the reported time.

| Metric | Timed region | Verified samples | Errors | Median (ms) | Range (ms) |
| --- | --- | --- | --- | --- | --- |
| `uia_cached_read` | `UIAEngine.read_window(hwnd)` to its return, including the COM worker handoff, cached tree extraction, and node records | 7 of 7 | 0 | 60.238 | 44.992 to 67.095 |
| `window_capture` | `capture.capture_window(hwnd)` to its return, including PrintWindow and GDI work | 7 of 7 | 0 | 16.864 | 13.230 to 22.180 |
| `invoke_to_observed_saved` | `UIAEngine.dispatch(hwnd, save_runtime_id, "press")` plus `read_window` polling until the status node reads `Saved` | 7 of 7 | 0 | 137.151 | 108.112 to 183.586 |
| `value_set_to_readback` | `UIAEngine.dispatch(hwnd, edit_runtime_id, "set", text=payload)` plus `read_window` polling until the edit value equals the payload | 7 of 7 | 0 | 143.087 | 110.594 to 180.004 |
| `noop_invoke` | `UIAEngine.dispatch(hwnd, noop_runtime_id, "press")` to its return only, with no polling loop | 7 of 7 | 0 | 68.531 | 51.587 to 84.821 |

The two `to_observed` and `to_readback` metrics include the full cached tree read inside `dispatch` and every `read_window` poll after it. They do not time only the COM pattern call. The `noop_invoke` metric does time only the dispatch call.

### Per-run values (ms)

| Metric | Run 1 | Run 2 | Run 3 | Run 4 | Run 5 | Run 6 | Run 7 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `uia_cached_read` | 67.095 | 63.844 | 63.059 | 60.238 | 44.992 | 55.386 | 54.018 |
| `window_capture` | 22.180 | 16.864 | 17.303 | 18.432 | 13.230 | 16.325 | 13.808 |
| `invoke_to_observed_saved` | 183.586 | 150.625 | 141.349 | 129.497 | 108.112 | 137.151 | 111.346 |
| `value_set_to_readback` | 166.554 | 160.474 | 143.087 | 180.004 | 125.776 | 131.834 | 110.594 |
| `noop_invoke` | 84.821 | 73.825 | 76.011 | 68.531 | 51.587 | 53.478 | 64.859 |

## Ground-truth checks

- `uia_cached_read`. Every sample passed the checks: `complete=True`, `unreadable=0`, the required names were present, and the UIA status and edit values equalled the direct Win32 `WM_GETTEXT` text. The printed sample ground-truth line was `nodes=12 scanned=13 unreadable=0 complete=True status='Ready' edit_value='bench b464d377 #-1'`.
- `window_capture`. Every sample passed the checks: the image size equalled the live `GetWindowRect` rectangle and the fixture's 660x520 rectangle, the bitmap was not uniform, and the method was `PrintWindow` or `PrintWindow(2)`. The printed sample ground-truth line was `size=660x520 mode=RGB method=PrintWindow luma=[0,255]`.
- `invoke_to_observed_saved`. Every sample returned `DispatchOutcome(sent=True, via='InvokePattern', error=None, uncertain=False)`. The first UIA status the poll observed was `Saved`, and the direct Win32 status text was `Saved`.
- `value_set_to_readback`. Every sample returned `DispatchOutcome(sent=True, via='ValuePattern', error=None, uncertain=False)`. The UIA readback equalled the run's unique payload, and the direct Win32 edit text matched that payload. The timed payloads were `bench b464d377 #00` through `bench b464d377 #06`.
- `noop_invoke`. Every sample returned `DispatchOutcome(sent=True, via='InvokePattern', error=None, uncertain=False)`. The Win32 status label, Win32 edit text, and UIA status text were unchanged, and the window stayed alive. The fixture gives its `Do nothing` button no handler, so state alone cannot show that the button received the action. Only `DispatchOutcome` reports that `InvokePattern.Invoke` returned.

Untimed setup used the backend to press `Reset` and poll until the status label read `Ready` before each `invoke_to_observed_saved` and `noop_invoke` sample. Discovery, warmup, and all verification reads were also untimed.

## Limits

- One host and one fixture. The results describe this Windows 11 build, CPU, and 12-node native Win32 fixture only. They do not support claims about other hardware, OS builds, DPI settings, control providers, browsers, or applications.
- One run. Each metric has 7 samples from a single harness invocation, which rotated the metric order between rounds. No cross-run repeatability or statistical test was done.
- Backend calls, not a product path. The numbers exclude the MCP server and protocol, tool selection, model time, OCR, PNG encoding, downscaling, network, and end-to-end task accuracy or token use. The default run also skips the optional `Engine.act` section.
- No comparison side. There is no before-and-after or competitor measurement here, so no speedup, regression, or "no measurable difference" verdict is made.
- No limiter attribution. The run did not profile, so it does not identify what bounds these latencies.
- Success is gated. A sample that fails its ground-truth checks counts as an error. Any metric with fewer than 7 verified samples or with errors makes the harness exit with code 1. This run had 0 errors in all five metrics and exited with code 0.

## Fixture and cleanup

The harness launches only its own child, [tests/fixtures/win32_window.py](../tests/fixtures/win32_window.py), as `Better Computer Use Benchmark b464d377`. It binds that child to a Job Object with kill-on-close and reads, captures, and dispatches only to that fixture window. It does not enumerate or act on other windows in the default run. The run had exclusive fixture time: no other fixture process was running.

The fixture reported launcher pid 7176, window owner pid 25520, hwnd 24184060, window rectangle `[120, 100, 780, 620]`, and client size `[634, 449]`. Cleanup output:

```
{"pid": 7176, "started": true, "title": "Better Computer Use Benchmark b464d377", "job_object_attached": true, "cleanup": "terminate() then wait", "exit_code": 1, "alive_after_stop": false, "stderr_tail": "", "job_closed": true, "window_owner_pid": 25520, "window_owner_alive_after_stop": false}
```

The cleanup `exit_code` of 1 is the terminated fixture child, not the harness. The harness exit code was 0. After the run, `Get-Process` confirmed that pids 7176 and 25520 were gone. The harness recorded no blockers.
