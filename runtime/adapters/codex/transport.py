"""Launch path of the Codex app-server transport; the code is the `transport/` package next to this file (unit P5).

The worker command (`command.py`) and the extension's connection host start `python .../adapters/codex/transport.py`,
so this path stays. Imports of `adapters.codex.transport` load the package, never this file.
"""
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    # The package directory `transport/` wins over this file on import, so this is not a self-import (ruff PLW0406
    # cannot tell the two apart).
    from importlib import import_module

    raise SystemExit(import_module("adapters.codex.transport").main())
