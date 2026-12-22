"""Read-only stdio smoke client for the bettercomputeruse MCP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, NoReturn, Sequence

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

EXPECTED_SERVER_NAME = "bettercomputeruse"
DEFAULT_CALL_TOOL = "targets"


class SmokeFailure(Exception):
    """A failed smoke check with a concise user-facing reason."""


class SmokeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, f"FAIL: {message}\n")


@dataclass(frozen=True, slots=True)
class SmokeConfig:
    command: str
    args: tuple[str, ...]
    env: dict[str, str]
    call_tool: str
    json_args: dict[str, Any]
    timeout: float


def _positive_seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return value


def _json_object(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError("must be a JSON object")
    return value


def _env_pair(raw: str) -> tuple[str, str]:
    name, separator, value = raw.partition("=")
    if not separator or not name:
        raise argparse.ArgumentTypeError("must be NAME=VALUE")
    if "\x00" in raw:
        raise argparse.ArgumentTypeError("must not contain a NUL byte")
    return name, value


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    # argparse treats option-like values such as "-m" as missing arguments unless
    # they use the --arg=value form. Normalize the documented space-separated form.
    normalized: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--arg" and index + 1 < len(argv):
            normalized.append(f"--arg={argv[index + 1]}")
            index += 2
        else:
            normalized.append(token)
            index += 1
    return normalized


def _parse_config(argv: Sequence[str]) -> SmokeConfig:
    parser = SmokeArgumentParser(
        description=(
            "Smoke-test a stdio MCP server. The default run initializes, lists "
            "tools, and calls only the read-only targets tool."
        )
    )
    parser.add_argument("--command", required=True, help="Server executable to launch.")
    parser.add_argument(
        "--arg",
        action="append",
        default=[],
        metavar="ARG",
        help="One argument for --command. Repeat once per argument, including option-like values such as -m.",
    )
    parser.add_argument(
        "--env",
        action="append",
        type=_env_pair,
        default=[],
        metavar="NAME=VALUE",
        help="Extra environment variable for the server process. Repeat for each variable, for example --env PYTHONPATH=src.",
    )
    parser.add_argument(
        "--call-tool",
        metavar="NAME",
        help=(
            "Call this listed tool instead of targets. Permits targets or a tool marked "
            "readOnlyHint that takes no window target and is not destructive."
        ),
    )
    parser.add_argument(
        "--json-args",
        type=_json_object,
        metavar="OBJECT",
        help="JSON object passed to --call-tool. Requires --call-tool; defaults to {} when omitted.",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_seconds,
        default=40.0,
        metavar="SECONDS",
        help="Deadline for initialize, list, and call; SDK shutdown still runs after expiry (default: 40).",
    )
    namespace = parser.parse_args(_normalize_argv(argv))
    if namespace.json_args is not None and namespace.call_tool is None:
        parser.error("--json-args requires --call-tool")
    call_tool = DEFAULT_CALL_TOOL if namespace.call_tool is None else namespace.call_tool
    if not call_tool:
        parser.error("--call-tool must not be empty")
    return SmokeConfig(
        command=namespace.command,
        args=tuple(namespace.arg),
        env=dict(namespace.env),
        call_tool=call_tool,
        json_args={} if namespace.json_args is None else namespace.json_args,
        timeout=namespace.timeout,
    )


def _ensure_safe_to_call(tool: Any) -> None:
    if tool.name == DEFAULT_CALL_TOOL:
        return
    annotations = tool.annotations
    read_only = annotations is not None and annotations.read_only_hint is True
    destructive = annotations is not None and annotations.destructive_hint is True
    properties = tool.input_schema.get("properties")
    argument_names = set(properties) if isinstance(properties, dict) else set()
    targets_a_window = bool(
        argument_names & {"target", "target_id", "target_token", "window", "window_id", "hwnd"}
    )
    if not read_only or destructive or targets_a_window:
        raise SmokeFailure(
            f"refusing --call-tool {tool.name!r}: the smoke client only calls targets "
            "or tools marked readOnlyHint that neither take a window target nor are destructive"
        )


def _describe_content(result: Any) -> str:
    content = list(result.content or [])
    counts: Counter[str] = Counter()
    for block in content:
        kind = getattr(block, "type", None)
        counts[kind if isinstance(kind, str) else type(block).__name__] += 1
    content_types = json.dumps(dict(sorted(counts.items())), ensure_ascii=False)
    structured = "present" if result.structured_content is not None else "absent"
    return (
        f"isError={result.is_error} content_count={len(content)} "
        f"content_types={content_types} structuredContent={structured}"
    )


async def _check_server(config: SmokeConfig) -> None:
    parameters = StdioServerParameters(
        command=config.command,
        args=list(config.args),
        env=config.env or None,
    )
    async with stdio_client(parameters) as (read_stream, write_stream):
        async with ClientSession(
            read_stream,
            write_stream,
            read_timeout_seconds=config.timeout,
        ) as session:
            initialized = await session.initialize()
            server_name = initialized.server_info.name
            if server_name != EXPECTED_SERVER_NAME:
                raise SmokeFailure(
                    f"serverInfo.name={server_name!r}, expected {EXPECTED_SERVER_NAME!r}"
                )
            print(
                f"INITIALIZED serverInfo.name={server_name} "
                f"serverInfo.version={initialized.server_info.version!r} "
                f"protocolVersion={initialized.protocol_version}",
                flush=True,
            )

            listing = await session.list_tools()
            tools = list(listing.tools)
            print(f"TOOLS count={len(tools)}", flush=True)
            for tool in tools:
                schema_keys = sorted(tool.input_schema)
                properties = tool.input_schema.get("properties")
                property_keys = sorted(properties) if isinstance(properties, dict) else []
                print(
                    f"TOOL name={tool.name} input_schema_keys={schema_keys} "
                    f"argument_keys={property_keys}",
                    flush=True,
                )

            requested = next(
                (tool for tool in tools if tool.name == config.call_tool), None
            )
            if requested is None:
                raise SmokeFailure(
                    f"tool {config.call_tool!r} was not returned by tools/list"
                )
            _ensure_safe_to_call(requested)
            print(
                f"CALL tool={config.call_tool} argument_keys={sorted(config.json_args)}",
                flush=True,
            )
            result = await session.call_tool(
                config.call_tool,
                arguments=config.json_args,
            )
            summary = _describe_content(result)
            print(f"RESULT tool={config.call_tool} {summary}", flush=True)
            if result.is_error:
                raise SmokeFailure(
                    f"tool {config.call_tool!r} returned isError=true; {summary}"
                )


async def _bounded_check(config: SmokeConfig) -> None:
    try:
        async with asyncio.timeout(config.timeout):
            await _check_server(config)
    except TimeoutError as exc:
        raise SmokeFailure(f"timed out after {config.timeout:g}s") from exc


def _exception_text(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        messages = [_exception_text(child) for child in exc.exceptions]
        return "; ".join(dict.fromkeys(messages))
    if isinstance(exc, SmokeFailure):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def main(argv: Sequence[str] | None = None) -> int:
    config = _parse_config(sys.argv[1:] if argv is None else argv)
    started = time.monotonic()
    print(
        f"RUN command={config.command!r} args={list(config.args)!r} "
        f"timeout={config.timeout:g}s",
        flush=True,
    )
    try:
        asyncio.run(_bounded_check(config))
    except SmokeFailure as exc:
        print(f"FAIL {exc}", flush=True)
        return 1
    except KeyboardInterrupt:
        print("FAIL interrupted", flush=True)
        return 130
    except Exception as exc:
        print(f"FAIL {_exception_text(exc)}", flush=True)
        return 1
    elapsed = time.monotonic() - started
    print(f"PASS stdio MCP smoke elapsed={elapsed:.2f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
