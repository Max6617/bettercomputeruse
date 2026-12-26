"""Generate the machine-local DSH bundle patch from a tracked template."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

BLOOD_TEMPLATE_REL = Path("bundle") / "cordis.patch.example.yml"
PYTHON_TEMPLATE_REL = Path("bundle") / "cordis.patch.python.example.yml"
BLOOD_BINARY_REL = Path("bcu.exe")
PYTHON_BINARY_REL = Path(".venv") / "Scripts" / "python.exe"
OUTPUT_REL = Path("bundle") / "cordis.patch.yml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Generate bundle/cordis.patch.yml with this repository's absolute path "
            "substituted for __REPO_ROOT__."
        ),
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "blood", "python"),
        default="auto",
        help=(
            "MCP server backend to configure: "
            "'auto' (default) prefers native Blood bcu.exe at the repository root and "
            "falls back to the archived legacy Python server; 'blood' forces Blood; "
            "'python' forces the legacy Python server."
        ),
    )
    return parser


def resolve_backend(root: Path, requested: str) -> tuple[str, Path, Path]:
    """Return (selected_backend, template_path, binary_path) for the requested backend."""
    blood_template = root / BLOOD_TEMPLATE_REL
    python_template = root / PYTHON_TEMPLATE_REL
    blood_binary = root / BLOOD_BINARY_REL
    python_binary = root / PYTHON_BINARY_REL

    if requested == "auto":
        if blood_binary.is_file() and blood_template.is_file():
            return "blood", blood_template, blood_binary
        if blood_template.is_file() and not python_binary.is_file():
            return "blood", blood_template, blood_binary
        return "python", python_template, python_binary
    if requested == "blood":
        return "blood", blood_template, blood_binary
    if requested == "python":
        return "python", python_template, python_binary
    raise ValueError(f"Unsupported backend: {requested}")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    selected, template, binary = resolve_backend(root, args.backend)
    output = root / OUTPUT_REL

    if not template.is_file():
        raise SystemExit(f"Bundle template not found: {template}")

    if not binary.is_file():
        hint = "Run .\\build.ps1 first to compile bcu.exe." if selected == "blood" else "Create .venv in legacy/python first."
        print(
            f"Warning: expected {selected} server binary not found at {binary}. {hint}",
            file=sys.stderr,
        )

    rendered = template.read_text(encoding="utf-8").replace("__REPO_ROOT__", root.as_posix())
    output.write_text(rendered, encoding="utf-8", newline="\n")
    print(f"Wrote {output} (backend={selected}, template={template.name})")
    print("Install the bundle directory from DeepSeek Harness Plugins, then enable Better computer use.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
