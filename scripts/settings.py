#!/usr/bin/env python3
"""Model, provider and execution settings the plugin owns (refactoring unit P11): show, set or import them.

The settings are the values every send applies, whichever host sends: role models, a conversation's own model,
Work isolation, role-pool hiring defaults and the models the host observed. Account usage windows are recorded once
per runtime home and drive the automatic provider switch (95%). Named presets and sets stay the extension's input
templates (decision Q2). `import` takes the extension's former VS Code settings and state once, without loss.
After a change the catalog screen snapshot is rewritten. Store: runtime/tasks/models/settings.py.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from execution.cli import JsonArgumentParser, add_project_argument  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import emit, error_document  # noqa: E402
from tasks.models import settings  # noqa: E402


def add_input(parser):
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input-file", type=Path, help="JSON document to apply")
    source.add_argument("--json", help="Inline JSON document to apply")


def build_parser():
    parser = JsonArgumentParser(prog="settings.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="Print the settings, the observed models, the fallback tables, account usage "
                                            "and the provider switch state")
    add_project_argument(show)
    change = commands.add_parser("set", help="Apply a partial settings document: sections roles, fastModes, sessions, "
                                             "execution, hire, observedModels (a null section or entry removes it) and "
                                             "accountUsage (account -> windows)")
    add_project_argument(change)
    add_input(change)
    change.add_argument("--expected-revision", type=int, help="Refuse the change when the settings changed since this revision")
    taken = commands.add_parser("import", help="Take the extension's former settings once (kind extension-settings); the payload "
                                               "is kept verbatim and values the plugin already holds are kept")
    add_project_argument(taken)
    add_input(taken)
    taken.add_argument("--force", action="store_true", help="Import again and let the payload replace the plugin's values")
    return parser


def read_input(args):
    try:
        if args.input_file is not None:
            return json.loads(args.input_file.read_text(encoding="utf-8"))
        return json.loads(args.json)
    except (OSError, UnicodeError, ValueError) as error:
        raise ContractError("model_settings_invalid", "settings input must be a readable JSON document") from error


def publish_catalog(root):
    # A failed snapshot write never undoes the stored change; `screen.py refresh` rewrites it.
    from screen import publish
    try:
        publish.publish(root, include_catalog=True)
    except (ContractError, OSError, ValueError):
        pass


def main(argv=None):
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        binding = runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
        if not binding["registered"]:
            raise ContractError("project_uninitialized", "project has no registered runtime; use exec.py init")
        root, runtime_root, home = Path(binding["projectRoot"]), Path(binding["runtimeRoot"]), Path(binding["home"])
        if args.command == "show":
            emit({"schemaVersion": 1, "kind": "model-settings", **settings.overview(runtime_root, home)})
            return 0
        if args.command == "set":
            result = settings.update(runtime_root, home, read_input(args), expected_revision=args.expected_revision)
        else:
            result = settings.import_values(runtime_root, home, read_input(args), force=args.force)
        publish_catalog(root)
        emit(result)
        return 0
    except ContractError as error:
        emit(error_document(error.code, error.message))
        return 2
    except (OSError, ValueError) as error:
        emit(error_document("runtime_failure", str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
