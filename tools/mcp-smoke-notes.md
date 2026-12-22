# MCP smoke client notes

Verified on 2026-12-17 from the repository root with Python 3.13.15 and installed `mcp` 2.3.0.

`tools/mcp_smoke.py` imports the installed SDK directly:

- `mcp.client.stdio.StdioServerParameters`
- `mcp.client.stdio.stdio_client`
- `mcp.client.session.ClientSession`

The client calls `ClientSession.initialize()`, checks `InitializeResult.server_info.name == "bettercomputeruse"`, calls `list_tools()`, prints each tool's top-level input schema keys and argument names, then calls `targets` with `{}`. It prints only `CallToolResult.is_error`, content block count and type counts, and whether structured content exists. It never prints text or image payloads.

The server package is currently installed editable in `.venv`, so the plain `.venv\Scripts\python.exe -m bettercomputeruse.server` command resolves. Before that install, the same command failed with `ModuleNotFoundError: No module named 'bettercomputeruse'`, and the smoke reported `FAIL MCPError: Connection closed` with exit 1. The client also supports repeatable `--env NAME=VALUE`; a pre-install run passed using `--env PYTHONPATH=src`.

## Default run

Exact command, from the repository root in Windows PowerShell:

```powershell
& '.venv\Scripts\python.exe' tools\mcp_smoke.py --command '.venv\Scripts\python.exe' --arg -m --arg bettercomputeruse.server
```

Observed output:

```text
RUN command='.venv\\Scripts\\python.exe' args=['-m', 'bettercomputeruse.server'] timeout=40s
INITIALIZED serverInfo.name=bettercomputeruse serverInfo.version='0.1.0' protocolVersion=2025-11-25
TOOLS count=3
TOOL name=targets input_schema_keys=['properties', 'title', 'type'] argument_keys=[]
TOOL name=look input_schema_keys=['properties', 'required', 'title', 'type'] argument_keys=['image', 'target', 'zoom']
TOOL name=act input_schema_keys=['properties', 'required', 'title', 'type'] argument_keys=['action', 'at', 'button', 'clicks', 'expect', 'foreground', 'keys', 'ref', 'target', 'text', 'wait_ms']
CALL tool=targets argument_keys=[]
RESULT tool=targets isError=False content_count=1 content_types={"text": 1} structuredContent=absent
PASS stdio MCP smoke elapsed=1.85s
```

Exit code was 0. The `targets` result had one text content block and no structured content. No result text was printed.

## Optional call and read-only guard

`--call-tool NAME` replaces the default `targets` call. `--json-args` is optional, requires `--call-tool`, and accepts only a JSON object.

This exact command passed with exit 0:

```powershell
& '.venv\Scripts\python.exe' tools\mcp_smoke.py --command '.venv\Scripts\python.exe' --arg -m --arg bettercomputeruse.server --call-tool targets --json-args '{}'
```

The guard only permits `targets`, or another listed tool when its MCP annotations say `readOnlyHint: true`, `destructiveHint` is not true, and its input schema has no window-targeting argument such as `target`, `window`, or `hwnd`. It rejects before `tools/call`. This is stricter than `readOnlyHint` alone because `look` is marked read-only but reads a selected window.

Both of these were refused before any tool call, with exit 1:

```powershell
& '.venv\Scripts\python.exe' tools\mcp_smoke.py --command '.venv\Scripts\python.exe' --arg -m --arg bettercomputeruse.server --call-tool look
& '.venv\Scripts\python.exe' tools\mcp_smoke.py --command '.venv\Scripts\python.exe' --arg -m --arg bettercomputeruse.server --call-tool act
```

The refusal line for each was:

```text
FAIL refusing --call-tool 'look': the smoke client only calls targets or tools marked readOnlyHint that neither take a window target nor are destructive
FAIL refusing --call-tool 'act': the smoke client only calls targets or tools marked readOnlyHint that neither take a window target nor are destructive
```

Windows PowerShell 5.1 strips unescaped inner double quotes when passing a JSON argument to a native executable. Backslash-escape them in that shell. For example, this refused `act` before calling it:

```powershell
& '.venv\Scripts\python.exe' tools\mcp_smoke.py --command '.venv\Scripts\python.exe' --arg -m --arg bettercomputeruse.server --call-tool act --json-args '{\"target\":\"t1\",\"action\":\"keys\",\"keys\":\"x\"}'
```

In a shell that passes argv unchanged, use ordinary JSON such as `--json-args '{"target":"t1","action":"keys","keys":"x"}'`.

## Failure and timeout checks

Unknown tool name:

```powershell
& '.venv\Scripts\python.exe' tools\mcp_smoke.py --command '.venv\Scripts\python.exe' --arg -m --arg bettercomputeruse.server --call-tool not_a_tool
```

Observed `FAIL tool 'not_a_tool' was not returned by tools/list` and exit 1.

Malformed CLI:

```powershell
& '.venv\Scripts\python.exe' tools\mcp_smoke.py --command py --json-args '{}'
```

Observed `FAIL: --json-args requires --call-tool` and exit 2.

The whole MCP run is under `asyncio.timeout(--timeout)`, and both `ClientSession` and `stdio_client` are async context managers, so cancellation unwinds the session and lets the SDK stop the server process tree. Passed `--timeout 2` to a non-responsive inline server:

```powershell
$code = "import time; time.sleep(60)"
& '.venv\Scripts\python.exe' tools\mcp_smoke.py --command '.venv\Scripts\python.exe' --arg -c --arg $code --timeout 2
```

Observed `FAIL timed out after 2s`, exit 1, wall time 5.30 seconds. The extra time was SDK shutdown after cancellation. A `Win32_Process` check for the inline server's unique sentinel found 0 leftover processes. The client uses the SDK's bounded shutdown path on both success and failure.

No server traceback or server functional bug appeared in the final runs. The only startup failure was the missing editable install described above.
