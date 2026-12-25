#!/usr/bin/env python3
"""Record, evaluate, publish and retrieve evidence-backed lessons (JSON input)."""
from __future__ import annotations

import argparse
from functools import partial
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
# The logic lives in runtime/documents/lessons.py (unit P3); the other names stay importable from this script.
from documents import lessons as lifecycle  # noqa: E402
from documents.catalog import read_lesson  # noqa: E402
from documents.lessons import (FACT_KINDS, SUPPORTED_FORMATS, LessonStorageError, atomic, body_store,  # noqa: E402
                               candidate_hash, check_root, describe, digest, find, identifier, locked, read_records,
                               records, required, run_directory, runtime_paths, safe, save, stamp, superproject)
from documents.packages import check_path  # noqa: E402
from documents.sync import sync  # noqa: E402
from execution.context import lessons as capture  # noqa: E402

# Run-fact actions (note, pending, brief) use the run-fact capture service of the execution layer.
operate = partial(lifecycle.operate, facts=capture)
run_items = partial(lifecycle.run_items, facts=capture)
brief = partial(lifecycle.brief, facts=capture)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root', required=True, type=Path)
    parser.add_argument('--documents-root', type=Path, help='Physical workspace containing docs; runtime identity stays --project-root')
    parser.add_argument('action', choices=['check', 'record', 'resolve', 'retrieve', 'audit', 'candidate', 'evaluate', 'publish', 'sync', 'apply', 'retire', 'recover', 'note', 'pending', 'brief'])
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument('--input', type=Path)
    inputs.add_argument('--input-json', help='Inline JSON payload; avoids temporary input files for read-only queries')
    parser.add_argument('--compact', action='store_true', help='Compact JSON output without dropping records, rules or diagnostics')
    args = parser.parse_args()
    json_options = {'ensure_ascii': False}
    if args.compact:
        json_options['separators'] = (',', ':')
    try:
        data = json.loads(args.input_json if args.input_json is not None else args.input.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('Input must be a JSON object')
        print(json.dumps(operate(args.project_root, args.action, data, args.documents_root), **json_options))
        return 0
    except LessonStorageError as error:
        print(json.dumps(error.diagnostic(), **json_options))
        return 1
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        print(json.dumps({'error': str(error)}, **json_options))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
