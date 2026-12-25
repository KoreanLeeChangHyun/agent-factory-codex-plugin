#!/usr/bin/env python3
"""Search project run evidence and lesson lifecycles, read originals and pin context selections.

Searches, reads, sync status and docs-audit are read-only. Selected history is evidence, never new authority.
The extension keeps the periodic documents check through docs-audit-set|record|fail|accept|import.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from system import cache_bytecode
cache_bytecode()
from execution.cli import JsonArgumentParser, add_project_argument
from execution.context.experience import operate
from storage import paths
from storage.errors import ContractError
from storage.files import emit, error_document


def build_parser():
    parser = JsonArgumentParser(prog='experience.py', description=__doc__)
    parser.add_argument('action', choices=['runs', 'lessons', 'read', 'select', 'sync-status', 'docs-audit', 'docs-audit-set',
                                           'docs-audit-record', 'docs-audit-fail', 'docs-audit-accept',
                                           'docs-audit-import'])
    add_project_argument(parser)
    parser.add_argument('--input-json', default='{}', help='Search query/scope/page, source identity and optional character page, or documents check fields')
    return parser


def main(argv=None):
    try:
        args = build_parser().parse_args(argv)
        root = args.project_root.resolve(strict=True)
        binding = paths.resolve(root, home=args.runtime_home, project_id=args.project_id)
        result = operate(root, args.action, json.loads(args.input_json), runtime_root=binding['runtimeRoot'])
        emit({'schemaVersion': 1, 'kind': 'project-experience', 'action': args.action, **result})
        return 0
    except (ValueError, OSError, ContractError) as error:
        emit(error_document(getattr(error, 'code', 'experience_failed'), str(error)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
