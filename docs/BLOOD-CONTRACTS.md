# BetterComputerUse (Blood) — Module Interface Contracts

All Blood source files live in `C:\Users\besen\bettercomputerusage\blood\src\` and declare `namespace bcu`.
Shared immutable types live in `blood/src/domain.blood`.
Shared Win32/COM `extern service` bindings live in `blood/src/ffi_sys.blood` (`WinUser`, `WinGdi`, `WinKernel`, `WinAdvapi`, `WinDwm`, `WinOle`, `WinShell`, `ComVtbl`, `WinAll`, `com_vtable_slot`, `com_release`).

## Blood `v0.0.23` Quick Rules (CRITICAL!)
- Read `C:\Users\besen\AppData\Local\blood\share\blood\skill\SKILL.md` and `references/language.md` before writing code!
- NO `let mut` (locals are mutable by default: `let x: u64 = 0; x += 1`).
- NO `/* */` comments (`//` and `///` only).
- NO `as` casts (use `.to_u64()`, `.to_i32()`, `.to_u32()`, `.to_u8()`, `.to_f64()`, etc.).
- NO `+` on `str` (use `"$a$b"` or `std.bytes.Bytes` / `s.push(t)`).
- NO `Option.Some { value: x }` — use `.Some(x)`, `.None`, `.Ok(x)`, `.Err(e)`.
- Parameters are read borrows by default; returning or storing a borrowed non-`Copy` parameter requires `.clone()` or `move param`.
- Pass `mut x` at call sites (`foo(mut x)`), except dot-calls supply receiver `mut` automatically (`v.push(x)`).
- Check & test with per-worker DB to avoid store lock contention:
  `& "C:\Users\besen\bettercomputerusage\blood\build.ps1" --db "$env:TEMP\bcu-db-<worker>" check`
  `& "C:\Users\besen\bettercomputerusage\blood\build.ps1" --db "$env:TEMP\bcu-db-<worker>" test <filter>`
  (Note: `blood.exe`, `clang.exe`, and MSVC libs live outside workspace, so run `build.ps1` with `BypassSandbox: true`!)

---

## Module 1: `blood/src/policy.blood` (Owner: `policy-core`)
```blood
pub enum ClaimKind {
    Value { ref_id: str, equals: str }
    Checked { ref_id: str, equals: bool }
    Selected { ref_id: str, equals: bool }
    Expanded { ref_id: str, equals: bool }
    Focused { ref_id: str, equals: bool }
    Enabled { ref_id: str, equals: bool }
    Appears { role: Option<str>, name: str }
    Gone { ref_id: str }
    TitleContains { text: str }
    TitleEquals { text: str }
    Closed
}

pub enum TriBool { True, False, Unknown }

pub struct NodeChange {
    pub ref_id: str
    pub fields: Vec<str>
    pub value: Option<str>
}

pub struct NodeDelta {
    pub added: Vec<Node>
    pub removed: Vec<str>
    pub changed: Vec<NodeChange>
}

pub struct WatchView {
    pub strikes: u64
    pub blocked: bool
    pub oscillating: bool
    pub hint: Option<str>
}

pub struct Watchdog { ... } // pub methods below

pub fn normalize_expect_json(raw_json: str) -> Vec<ClaimKind> fails { HarnessError }
pub fn claims_to_json(claims: Vec<ClaimKind>) -> str
pub fn claim_is_state_on_ref(c: ClaimKind, target_ref: str) -> bool
pub fn claim_referenced_refs(claims: Vec<ClaimKind>) -> Vec<str>
pub fn evaluate_claims(claims: Vec<ClaimKind>, nodes: Vec<Node>, title: str, exists: bool, complete: bool) -> TriBool
pub fn choose_press_pattern(node: UiaNode) -> Option<str>
pub fn derive_default_claims(action: str, node: Option<Node>, pattern: Option<str>, text: Option<str>) -> Option<Vec<ClaimKind>>
pub fn state_signature(nodes: Vec<Node>, title: str, exists: bool, peer_fingerprint: str) -> str
pub fn diff_nodes(before: Option<Vec<Node>>, after: Vec<Node>) -> NodeDelta
pub fn filter_nodes(nodes: Vec<Node>, filter: LookFilter) -> Vec<Node>
pub fn Watchdog.new(strike_limit: u64, history: u64) -> Watchdog
pub fn Watchdog.check(w: Watchdog, key: str, baseline_sig: str) fails { HarnessError }
pub fn Watchdog.record(mut w: Watchdog, key: str, baseline_sig: str, after_sig: str, verdict: str) -> WatchView
pub fn Watchdog.reset(mut w: Watchdog)
```

---

## Module 2: `blood/src/win32_window.blood` (Owner: `win32-window`)
```blood
pub fn enable_dpi_awareness() -> bool needs { WinUser, WinKernel }
pub fn is_window(hwnd: u64) -> bool needs { WinUser }
pub fn get_foreground_hwnd() -> u64 needs { WinUser }
pub fn is_foreground(hwnd: u64) -> bool needs { WinUser }
pub fn get_window_rect_opt(hwnd: u64) -> Option<Rect> needs { WinUser }
pub fn process_start_time(pid: u32) -> u64 needs { WinKernel }
pub fn integrity_differs(hwnd: u64) -> bool needs { std.Unsafe, WinUser, WinKernel, WinAdvapi }
pub fn list_windows() -> Vec<WindowInfo> needs { std.Unsafe, WinUser, WinKernel, WinAdvapi, WinDwm }
pub fn get_window_info(hwnd: u64) -> Option<WindowInfo> needs { std.Unsafe, WinUser, WinKernel, WinAdvapi, WinDwm }
pub fn window_at_point(screen_x: i32, screen_y: i32) -> Option<u64> needs { WinUser, WinKernel }
pub fn activate_window(hwnd: u64, timeout_ms: u64) -> bool needs { std.Unsafe, WinUser, WinKernel, WinAdvapi }
pub fn ensure_foreground(hwnd: u64, allow_activate: bool) -> (bool, str) needs { std.Unsafe, WinUser, WinKernel, WinAdvapi }
pub fn is_secure_desktop() -> bool needs { WinUser, WinKernel }
pub fn window_manage(hwnd: u64, op: str, x: Option<i32>, y: Option<i32>, w: Option<i32>, h: Option<i32>) -> bool needs { std.Unsafe, WinUser, WinKernel, WinAdvapi }
```

---

## Module 3: `blood/src/win32_input.blood` (Owner: `win32-input`)
```blood
pub fn validate_keys(keys_list: Vec<str>) fails { HarnessError }
pub fn parse_chord_string(raw: str) -> Vec<str> fails { HarnessError }
pub fn validate_text(text: str) fails { HarnessError }
pub fn send_click(screen_x: i32, screen_y: i32, button: str, clicks: u32) needs { WinUser, WinKernel } fails { HarnessError }
pub fn send_drag(start_x: i32, start_y: i32, end_x: i32, end_y: i32, button: str, duration_ms: u32, steps: u32) needs { WinUser, WinKernel } fails { HarnessError }
pub fn send_scroll(screen_x: i32, screen_y: i32, direction: str, amount: i32) needs { WinUser, WinKernel } fails { HarnessError }
pub fn send_hover(screen_x: i32, screen_y: i32) needs { WinUser, WinKernel } fails { HarnessError }
pub fn send_keys(keys_list: Vec<str>) needs { WinUser, WinKernel } fails { HarnessError }
pub fn send_text(text: str) needs { WinUser, WinKernel } fails { HarnessError }
```

---

## Module 4: `blood/src/uia.blood` (Owner: `uia-com`)
```blood
pub struct UiaClient { ... } // holds live COM pointers (IUIAutomation*, IUIAutomationCacheRequest*, IUIAutomationTreeWalker*)

pub fn UiaClient.init() -> UiaClient needs { std.Unsafe, WinUser, WinKernel, WinOle, ComVtbl }
pub fn UiaClient.close(mut c: UiaClient) needs { std.Unsafe, WinOle, ComVtbl }
pub fn UiaClient.read_window(c: UiaClient, hwnd: u64, max_nodes: u64, max_depth: u32) -> UiaRead needs { std.Unsafe, WinUser, WinOle, ComVtbl }
pub fn UiaClient.dispatch(
    c: UiaClient,
    hwnd: u64,
    runtime_id: Vec<i32>,
    action: str,
    text: Option<str>,
    press_pattern: Option<str>,
    scroll_dir: Option<str>,
    scroll_amount: i32,
    expected_role: Option<str>,
    expected_name: Option<str>,
    expected_automation_id: Option<str>,
    expected_enabled: Option<bool>,
) -> DispatchOutcome needs { std.Unsafe, WinUser, WinOle, ComVtbl }
```

---

## Module 5: `blood/src/capture.blood` (Owner: `capture-vision`)
```blood
pub struct PixelDiffResult {
    pub resize_changed: bool
    pub changed_pixels: u64
    pub total_pixels: u64
    pub ratio: f64
    pub percent: f64
    pub bbox: Option<Rect>
}

pub fn capture_window(hwnd: u64) -> (RgbImage, str) needs { std.Unsafe, WinUser, WinGdi, WinKernel } fails { HarnessError }
pub fn mask_passwords(img: RgbImage, secret_rects: Vec<Rect>, capture_rect: Rect, pad: i32) -> RgbImage
pub fn pixel_diff(before: RgbImage, after: RgbImage, threshold: u8) -> PixelDiffResult
pub fn patch_changed(before: RgbImage, after: RgbImage, nx: i32, ny: i32, radius: i32, threshold: u8, max_changed: u64) -> bool
pub fn downscale(img: RgbImage, max_edge: u32) -> (RgbImage, f64)
pub fn fit_zoom(img: RgbImage, box_rect: Rect, scale: Option<u32>, max_edge: u32) -> (RgbImage, u32) fails { HarnessError }
pub fn render_som(img: RgbImage, marks: Vec<SomMark>) -> RgbImage
pub fn encode_png(img: RgbImage) -> Vec<u8>
```

---

## Module 6: `blood/src/extras.blood` (Owner: `tools-extras`)
```blood
pub struct LaunchResult {
    pub pid: u32
    pub hwnd: Option<u64>
    pub elapsed_ms: u64
}

pub struct ShellResult {
    pub exit_code: i32
    pub stdout: str
    pub stderr: str
    pub timed_out: bool
    pub elapsed_ms: u64
    pub truncated: bool
}

pub fn clipboard_get(max_chars: u64) -> str needs { std.Unsafe, WinUser, WinKernel } fails { HarnessError }
pub fn clipboard_set(text: str) needs { std.Unsafe, WinUser, WinKernel } fails { HarnessError }
pub fn clipboard_clear() needs { WinUser, WinKernel } fails { HarnessError }
pub fn launch_app(command: str, args: Vec<str>, cwd: Option<str>, wait_window_ms: u64) -> LaunchResult needs { std.Unsafe, WinUser, WinKernel, WinAdvapi, WinDwm } fails { HarnessError }
pub fn run_shell(command: str, cwd: Option<str>, timeout_ms: u64) -> ShellResult needs { std.sys.Process } fails { HarnessError }
```

---

## Module 7: `blood/src/json_wire.blood` (Owner: `json-wire`)
```blood
pub struct JsonWriter { pub buf: std.bytes.Bytes, ... }
pub fn JsonWriter.new() -> JsonWriter
pub fn JsonWriter.with_capacity(cap: u64) -> JsonWriter
pub fn JsonWriter.obj_begin(mut w: JsonWriter)
pub fn JsonWriter.obj_end(mut w: JsonWriter)
pub fn JsonWriter.arr_begin(mut w: JsonWriter)
pub fn JsonWriter.arr_end(mut w: JsonWriter)
pub fn JsonWriter.key(mut w: JsonWriter, k: str)
pub fn JsonWriter.val_str(mut w: JsonWriter, v: str)
pub fn JsonWriter.val_i64(mut w: JsonWriter, v: i64)
pub fn JsonWriter.val_u64(mut w: JsonWriter, v: u64)
pub fn JsonWriter.val_f64(mut w: JsonWriter, v: f64)
pub fn JsonWriter.val_bool(mut w: JsonWriter, v: bool)
pub fn JsonWriter.val_null(mut w: JsonWriter)
pub fn JsonWriter.val_raw(mut w: JsonWriter, raw: str)
pub fn JsonWriter.kv_str(mut w: JsonWriter, k: str, v: str)
pub fn JsonWriter.kv_i64(mut w: JsonWriter, k: str, v: i64)
pub fn JsonWriter.kv_u64(mut w: JsonWriter, k: str, v: u64)
pub fn JsonWriter.kv_f64(mut w: JsonWriter, k: str, v: f64)
pub fn JsonWriter.kv_bool(mut w: JsonWriter, k: str, v: bool)
pub fn JsonWriter.kv_null(mut w: JsonWriter, k: str)
pub fn JsonWriter.kv_raw(mut w: JsonWriter, k: str, raw: str)
pub fn JsonWriter.finish(move w: JsonWriter) -> str

pub fn write_node_wire(mut w: JsonWriter, node: Node, include_ref: bool)
pub fn write_node_delta(mut w: JsonWriter, delta: NodeDelta)
pub fn write_view_meta(mut w: JsonWriter, v: View)
pub fn write_som_marks(mut w: JsonWriter, marks: Vec<SomMark>)
pub fn format_error_json(err: HarnessError) -> str

// MCP JSON-RPC 2.0 envelopes
pub fn mcp_initialize_result(protocol_version: str) -> str
pub fn mcp_tools_list_result() -> str
pub fn mcp_tool_content_result(payload_json: str, image_png: Option<Vec<u8>>, mime: str, is_error: bool) -> str
pub fn mcp_jsonrpc_ok(id_raw: str, result_raw: str) -> str
pub fn mcp_jsonrpc_err(id_raw: str, code: i64, message: str) -> str
```

---

## Module 8: `blood/src/engine.blood` (Owner: `engine-core`)
```blood
pub struct ToolOutput {
    pub payload_json: str
    pub image_png: Option<Vec<u8>>
    pub mime: str
}

pub struct Engine { ... }

pub fn Engine.new(allow_processes_env: Option<str>) -> Engine needs { std.Unsafe, WinAll }
pub fn Engine.close(mut e: Engine) needs { std.Unsafe, WinOle, ComVtbl }
pub fn Engine.dispatch_tool(mut e: Engine, tool_name: str, args_json: str) -> ToolOutput needs { std.Unsafe, WinAll, std.sys.Process } fails { HarnessError }
pub fn Engine.run_backend_bench(mut e: Engine, hwnd: u64, samples: u64, run_id: str) -> str needs { std.Unsafe, WinAll } fails { HarnessError }
```
