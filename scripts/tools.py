#!/usr/bin/env python3
"""The Agent Factory tools tree under the runtime home (`tools/`): what it holds, and the managed install.

The plugin is the tree's one writer (runtime/system/tools.py). `install` installs or repairs the managed
environment (Python, Git, Node.js with npm and PyYAML) from a pinned, checksum-verified micromamba; test tools
install through `testing.py setup`. Only the extension's first-run bootstrap, before a plugin can run, installs
elsewhere, and it takes the same lock. The host calls this; agents do not.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from execution.cli import JsonArgumentParser  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import emit, error_document  # noqa: E402
from system import tools  # noqa: E402


def build_parser():
    parser = JsonArgumentParser(prog="tools.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("status", "Paths and presence of the managed software and the test tools, and whether an install runs; read-only"),
                       ("install", "Install or repair the managed environment; refuses while another install holds the lock")):
        commands.add_parser(name, help=text).add_argument("--runtime-home", type=Path)
    return parser


def main(argv=None):
    try:
        args = build_parser().parse_args(argv)
        root = tools.root(runtime_paths.home_path(args.runtime_home))
        emit(tools.status(root) if args.command == "status" else tools.install_software(root))
        return 0
    except tools.ToolError as error:
        emit(error_document(error.code, str(error)))
        return 1
    except (ContractError, OSError) as error:
        emit(error_document(error.code if isinstance(error, ContractError) else "tools_failed", str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
