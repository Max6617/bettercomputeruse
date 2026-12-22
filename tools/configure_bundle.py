"""Generate the machine-local DSH bundle patch from the tracked template."""

from __future__ import annotations

from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    template = root / "bundle" / "cordis.patch.example.yml"
    output = root / "bundle" / "cordis.patch.yml"
    if not template.is_file():
        raise SystemExit(f"Bundle template not found: {template}")
    rendered = template.read_text(encoding="utf-8").replace("__REPO_ROOT__", root.as_posix())
    output.write_text(rendered, encoding="utf-8", newline="\n")
    print(f"Wrote {output}")
    print("Install the bundle directory from DeepSeek Harness Plugins, then enable Better computer use.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
