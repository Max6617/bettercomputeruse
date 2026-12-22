# Verification record

Verified on 17 December 2026 on the Windows host used for development. The live tests start only project-owned fixtures and terminate them in cleanup.

## Automated suites

| Command | Result | Scope |
| --- | --- | --- |
| `.venv\Scripts\python.exe -m pytest tests/test_policy.py tests/test_ocr.py -q --timeout=20 -p no:cacheprovider` | 233 passed | claims, tri-valued evaluation, exact internal values, signatures, watchdog, optional WinRT OCR helper |
| `.venv\Scripts\python.exe -m pytest tests/test_uia_backend.py -q --timeout=60 -p no:cacheprovider` | 11 passed | cached COM UIA traversal, semantic patterns, password redaction, vanishing windows |
| `.venv\Scripts\python.exe -m pytest tests/test_win32_backend.py -q --timeout=45 -p no:cacheprovider` | 15 passed | DPI, window inventory, integrity, capture, masking, pixel diff, zoom helpers, foreground input paths |
| `.venv\Scripts\python.exe -m pytest tests/test_engine_live.py -q --timeout=60 -p no:cacheprovider` | 9 passed | end-to-end Engine transaction against the native Win32 fixture |
| `.venv\Scripts\python.exe -m pytest tests/test_tk_capture_backend.py -q --timeout=60 -p no:cacheprovider` | 1 passed | sparse Tk window capture and a real visual click path |
| `.venv\Scripts\python.exe -m pytest tests/test_tk_engine_live.py -q --timeout=60 -p no:cacheprovider` | 1 passed | real Engine on a sparse Tk canvas: auto image, mapped click, changed verdict, state-file advance |
| `.venv\Scripts\python.exe -m pytest tests/test_redteam_regressions.py -q --timeout=30 -p no:cacheprovider` | 18 passed | incomplete-read image suppression, acted-control ALREADY, ambiguous poison, dangerous keys, exact raw values, focus exclusion |
| `.venv\Scripts\python.exe tools\mcp_smoke.py --command .venv\Scripts\python.exe --arg -m --arg bettercomputeruse.server` | PASS, 1.87 s | initialize, tool list (3 tools), and a real `targets` call over MCP stdio |
| `.venv\Scripts\python.exe -m pytest tests -q --timeout=60 -p no:cacheprovider` | **288 passed in 34.32 s** | complete deterministic and live suite after final fixes |

The Win32 tests must not minimize a shared fixture in the middle of the batch. An earlier batch hung after doing that; the isolate-and-restore check was removed from the batch, after which all 15 passed in 15.37 s.

## Installed in DeepSeek Harness

`plugin_manager install_bundle` installed `<repo-root>/bundle` as `@local/bettercomputeruse` version 1.0.0. The result reported `application: "applied"`, `enabled: true`, `warnings: []`.

The installed MCP client launched:

```text
<repo-root>/.venv/Scripts/python.exe -m bettercomputeruse.server
```

DSH registered these live model tools:

- `mcp__bettercomputeruse__targets`
- `mcp__bettercomputeruse__look`
- `mcp__bettercomputeruse__act`

Their schemas came from the running server. The existing built-in `cua` tools were not changed.

## Live DSH tool calls

A project-owned native fixture was launched with the unique title `BCU DSH E2E` and pid 20336. Only that fixture was driven. Results below are from the actual DSH-exposed `mcp__bettercomputeruse__*` tools, not only from an in-process test.

1. `targets` listed four windows, including `t4`, `python.exe`, title `BCU DSH E2E`, bounds `[120,100,660,520]`, `foreground:false`, `elevated:false`.
2. `look {"target":"t4"}` returned snapshot `s1`, `coverage.complete:true`, and named nodes: `e2 Edit "Name"` with value `initial name`, `e4 Edit "API key"` with `password:true` and no value, `e5 CheckBox "Enable feature"` (unchecked, toggle), `e6 Button "Save"` (invoke), `e7 Button "Do nothing"`, `e8 Button "Delayed save"`.
3. `act {"target":"t4","action":"set","ref":"e2","text":"DSH verified"}` returned `verdict:"confirmed"`, `via:"ValuePattern"`, `claim:[{"value":{"ref":"e2","equals":"DSH verified"}}]`, `claim_met:true`, snapshot `s5`. The delta showed the new value read-back.
4. `act {"target":"t4","action":"press","ref":"e5"}` returned `verdict:"confirmed"`, `via:"TogglePattern"`, snapshot `s9`. The delta showed `states` changed for the checkbox.
5. `act {"target":"t4","action":"press","ref":"e6","expect":{"appears":{"role":"Text","name":"Saved"}}}` returned `verdict:"confirmed"`, `via:"InvokePattern"`, snapshot `s13`, with a fresh node `e12 Text "Saved"` replacing the old status name.
6. The first `act {"target":"t4","action":"press","ref":"e7"}` (a genuinely inert button) returned `verdict:"unchanged"`, `watch.strikes:1`, snapshot `s26`.
7. The second identical press returned `verdict:"unchanged"`, `watch.strikes:2`, `watch.blocked:true`, snapshot `s39`.
8. The third identical press returned a tool error with `isError:true` in the protocol bridge and `error.code:"LOOP_BLOCKED"` with snapshot `s40` as fresh state. The server refused before dispatch.

This established the full DSH path: bundle row, stdio spawn, tool discovery, schema, text results, images encoded by the same functions, semantic read-back, derived claims, explicit claims, honest no-op, and pre-dispatch loop refusal.

## Research evidence reused

An internal native feasibility prototype measured a cached native UIA read of 13 nodes at median 48.281 ms over 12 runs (range 40.993 to 55.455 ms). Background Invoke of Save produced `SAVED` 5 of 5 times (median 1.363 ms, range 0.410 to 4.530 ms), while a deliberate no-op Invoke returned normally 5 of 5 times and changed nothing. That is why a return value is never treated as proof. An asynchronous button reached its terminal state about 512 ms after Invoke returned. PrintWindow flag 0 captured controls and OCR returned eight lines without reading the password bullets or secret.

These are single-host fixture observations, not general speed or accuracy claims.

## Known limits

- Only controls that advertise a supported UI Automation pattern or expose a clickable center can be pressed; custom canvas apps use the opt-in image path.
- `IsPassword` masking is best effort. UIA may omit or misreport fields. Automatic screenshots are withheld when the read is incomplete; explicit `image:"always"` is an informed opt-in.
- `confirmed` proves that the stated observable claim held for 250 ms. It does not prove that the user's larger goal was achieved, that data reached disk, or that the app will not change later.
- `unchanged` covers a finite deadline. It does not prove that no side effect happened.
- A provider call that hangs is bounded by a client-side deadline and returns an incomplete read or ambiguous dispatch, but its underlying Windows worker thread may remain stuck until the server process is restarted.
- `BCU_ALLOW_PROCESSES` filters by process basename and is not a security boundary. DSH tool policy remains the authority for which tools the model can call.
- No clipboard use, no secret vault, scroll, or macro replay is in this version. The optional OCR helper is not exposed as an MCP tool.

## Live Paint drawing test

After the first verification round, Paint was used as a real standalone canvas test. Paint was started as ordinary process setup; all inspection and drawing afterwards used the DSH-exposed `mcp__bettercomputeruse__*` tools.

The new MCP initially had no drag action, so it was extended with an interpolated pointer `drag`, image-only `look` refreshes (`include_nodes:false`), and pixel evidence for pointer actions even on accessibility-rich windows. These changes were compiled, all 288 automated tests were rerun and passed, and the DSH MCP client was restarted.

The Paint window was a German-locale Paint with 115 accessibility nodes and a 1729 by 1080 white canvas. The MCP path used `look` for a masked window image and returned-image view, then:

- refreshed the view before each pointer gesture;
- selected colors through UIA `press` on palette `ListItem`s;
- selected the brush through an actual pointer click when UIA selection state alone proved ambiguous;
- drew the roof with three `drag` calls and the walls with three more;
- drew the door and window outlines with seven more drags;
- selected the fill bucket with a pointer click, then filled the roof red, walls gold, door brown, and window light blue with four pointer clicks.

The first short 400 ms drag only deposited endpoint dots because Paint coalesced or ignored the faster motion. Repeating with an explicit 1500 ms interpolated drag produced a continuous line. The default is now 1000 ms and the README advises slower durations for drawing apps. A first pointer click after returning from the color palette sometimes only moved the pointer into the canvas; a second click in the new view applied the fill. The resulting drawing is in [paint-house.png](../artifacts/paint-house.png). Paint was left open and foreground with the unsaved drawing.

This live test exercised actual DSH tool registration, view invalidation, pointer coordinates, drag interpolation, UIA color/tool selection, pixel-change verdicts, and visual inspection. It is in addition to the 288 automated tests.
