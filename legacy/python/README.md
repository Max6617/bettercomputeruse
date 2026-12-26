# Legacy Python Implementation (v1.0.0)

This directory archives the original Python 3.12/3.13 implementation of **Better computer use** (`v1.0.0`) before the 100% pure Blood (`v2.0.0-blood`) rewrite became the main codebase at the repository root.

The exact pre-rewrite repository snapshot is also preserved as the Git tag `v1.0.0-python`:

```powershell
git checkout v1.0.0-python
```

## Why it is kept here

- **Reproducible A/B benchmarks**: `tools/compare_blood_vs_python.py` and `tools/test_blood_mcp_parity.py` run the native Blood server (`bcu.exe`) side-by-side against this legacy Python server using the Win32 and Tk fixtures under `legacy/python/tests/fixtures/`.
- **Optional fallback**: `python tools/configure_bundle.py --backend python` can still generate a DeepSeek Harness bundle pointing at this archived Python server.

## Running legacy Python tests

```powershell
cd legacy/python
uv sync
uv run pytest
```
