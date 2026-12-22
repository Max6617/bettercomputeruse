# Architecture

Better computer use is an independent stdio MCP sidecar for Windows desktop control. An input call can succeed before the UI changes, and a model can repeat a no-op or read focus as progress. The server turns one action into an observation transaction with a bounded verdict and retry memory. The [README](../README.md) lists the tools and commands.

## Why a sidecar

DSH already has computer-use tools. The server runs as a separate MCP process and imports no DSH provider API. Its rules stay testable in an ordinary process and Windows state stays out of DSH.

The process boundary is also the state boundary. Target tokens, refs, snapshots, views, and retry memory disappear with the server. The tradeoff is two computer-use tool sets on one desktop. DSH's built-in `cua` tools share neither snapshots nor watchdog, so using both on one window can race. This server is deliberately smaller than a general automation language.

DSH tool policy decides which calls the model may make. The server adds no per-app prompts or grant store. Its process filter is a selection aid, not a boundary.

## Domain and ownership

`domain.py` holds immutable records that adapters return and policy consumes.

- `Engine` owns target tokens, one current snapshot per target, ref and view numbering, a serialization lock, and a watchdog per target. It coordinates observation, dispatch, polling, and results.
- `UIAEngine` owns one dedicated COM worker thread and its UI Automation objects. It traverses a cached control view, finds patterns, rechecks control identity, and applies read and dispatch timeouts.
- `win32.py` owns physical geometry, DPI awareness, window facts, integrity comparison, foreground checks, focus restoration, and real pointer and keyboard input.
- `capture.py` owns `PrintWindow` pixels, password masking, scaling, zoom crops, PNG encoding, and pixel differences.
- `policy.py` owns claim validation and evaluation, derived claims, press priority, signatures, deltas, and watchdog rules. It calls no Windows API.
- `server.py` owns the MCP schemas, JSON, image content, annotations, and stable error text. `ocr.py` is an optional helper that the server never imports.

## Transaction flow

`targets` assigns tokens and `look` builds a snapshot. A successful `act` follows a fixed sequence.

1. Validate arguments before activation, including action shape, text, coordinates, and chords.
2. Resolve the live target, apply the process filter, reject higher or unknown integrity, and take a fresh baseline.
3. Resolve a ref against the baseline binding, or a view to physical coordinates. A view also needs unchanged geometry and a nearby pixel check.
4. Normalize an explicit claim, or derive one for `set` and state-changing `press`. Evaluate `already` only for an idempotent state claim about the control being acted on. Elsewhere it never skips dispatch.
5. Build an attempt key without refs or view ids, check watchdog memory, and dispatch once.
6. Probe until the claim holds, a change settles, or the deadline expires. Return the verdict, delta, and evidence, then update retry memory.

The default budget is 1600 ms with 60 ms polling. `confirmed` requires the claim to hold continuously for 250 ms. Without a proven claim, `changed` requires a baseline difference to stay quiet for 250 ms. `ambiguous` covers unknown claims, unsettled changes, timeouts, and uncertain dispatch. Claim lists use three-valued AND: one false claim wins, otherwise an unknown claim makes the result unknown. Negative existence claims need a complete read. A verdict covers this short window, not the user's goal.

## References, views, and recovery

Refs such as `e7` are local to a target. A binding records runtime id, role, automation id, name, and enabled state. A new snapshot may retain the ref. Dispatch re-observes and resolves it against the new baseline. Before invoking a UIA pattern, the worker matches the full recorded identity again on a fresh read; a mismatch makes no handler call. A stale refusal returns the baseline as `fresh`.

Views such as `v2` are output images, not window handles. A full-window view records its source rectangle, original and shown sizes, and snapshot. A zoom adds a native crop and integer scale. Mapping converts returned and physical screen pixels. A click checks the old geometry, capture, and a 49 by 49 pixel neighborhood around the target against the new baseline. Changed pixels above the threshold return `VIEW_STALE`.

Watchdog keys include target process, action, stable subject, and arguments. Press and set subjects use control runtime id and role. Two unchanged results from one baseline block the next identical attempt before input. `changed` and `confirmed` clear that attempt's memory. `already`, `closed`, and `look` clear nothing. `ambiguous` poisons the attempt and baseline until the state changes. Four stable states alternating A, B, A, B set `oscillating`; the flag alone refuses nothing.

## Pixels, coordinates, and trust

Coordinates are physical screen pixels with per-monitor DPI awareness. Virtual-screen origins may be negative, so mapping and masks clip against the window origin.

Capture uses `PrintWindow` on the target, trying the full-content flag when needed. It rejects minimized windows, failed calls, size mismatches, uniform blank images, and geometry that changes during capture. Password rectangles reported by UIA are painted opaque gray with a four pixel margin on a copy before downscale, comparison, hashing, or return. Automatic images require a complete read. An incomplete read suppresses them. `image:"always"` may release one with a privacy warning because the server cannot rule out an unreported secret field.

A normal accessibility tree uses semantic evidence for UIA pattern actions. Its signature covers the title, each returned node's runtime id, role, text, raw non-secret value, enabled state, password flag, states, rectangle, and same-process peer-window facts. It omits refs and focus. Focus movement and pixel-only caret or title-bar chrome do not reset strikes. Pixels affect verdicts for pointer actions (`click`, `drag`, and a patternless `press`) and when the baseline read is incomplete or has no actionable nodes. A channel delta above 24 with at least 64 changed pixels counts as change. This keeps caret noise out of pattern verdicts while letting pointer drawing on an accessible canvas such as Paint report `changed`. Drag interpolates a bounded, configurable path and releases its button in `finally`; a slower duration helps apps that ignore rapid pointer motion.

Captures can be stale, obscured, or animated; UIA coverage depends on the provider. Treat both channels as observations, not instructions.

## Red-team limits and tradeoffs

Red-team fixes made choices more conservative. Incomplete reads suppress automatic images, and forced images warn. Claim confirmation needs a dwell period. Negative claims cannot resolve from partial trees. Key chords are checked before activation, and shell-switching chords are rejected. Stale identities refuse dispatch. Bounded UIA waits return an incomplete read or uncertain dispatch, which poisons retry. Slow providers can produce `ambiguous` verdicts.

Password masking covers only fields Windows flags and the UIA read returns. It cannot protect unflagged secrets or text revealed elsewhere, so `image:"always"` is a deliberate exposure decision. The server holds no desktop lock. Focus can change between a foreground check and input, `OBSCURED` is a point-in-time check, and background UIA patterns are best effort. Pointer and keyboard routes require foreground.

`BCU_ALLOW_PROCESSES` filters executable basenames and is not a boundary. A rename defeats it, and unset, empty, or `*` admits all standard-user windows. Higher or unknown integrity windows are blocked, but the server never elevates or sandboxes other apps. It has no clipboard, scroll, hover, launch, or file operation. OCR is an optional helper whose output is never verification evidence.
