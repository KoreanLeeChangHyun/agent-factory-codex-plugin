#!/usr/bin/env python3
"""Search the live Original, Refined, Progress and Lessons Learned Document catalog."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
# The logic lives in runtime/documents/ (unit P3); the other names stay importable from this script.
from documents import search as document_search  # noqa: E402
from documents.catalog import (CATALOG_TYPES, TYPE_ALIASES, build_catalog, catalog_entry,  # noqa: E402
                               contract_entry, lesson_entry)
from documents.packages import check_path, inventory  # noqa: E402
from documents.search import document_id, read_document, search, sections, snapshot  # noqa: E402
from storage.errors import ContractError  # noqa: E402


def read_selections(root, selections, documents_root=None):
    """Read explicit sources in order; publish no partial or mixed-revision bundle."""
    from execution.context.documents import validate

    selections = validate({'selections': selections})['selections']
    return document_search.read_selections(root, selections, documents_root)


def encode_result(result, *, compact=False, pretty=False):
    """Keep the inline value by default, without indentation for its model reader; opt in to lossless source sharing."""
    if pretty:
        return json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
    inline = json.dumps(result, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    if not compact:
        return inline
    if result.get('kind') in ('document-read', 'document-read-context'):
        from execution.context.documents import encode_context

        bundle = result if result['kind'] == 'document-read-context' else dict(
            schemaVersion=result['schemaVersion'], kind='document-read-context',
            reads=[result], candidates=[])
        shared, metrics = encode_context(bundle)
        if (metrics['contextLayout'] == 'shared-sources-v1'
                and len(shared.encode('utf-8')) < len(inline.encode('utf-8'))):
            return shared
    return inline


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--query")
    operation.add_argument("--read-path", help="Canonical project-relative Document or docs/skills text path")
    operation.add_argument("--read-selections-file", type=Path,
                           help="JSON array of canonical path, optional anchor/revision objects; one complete read bundle")
    parser.add_argument("--anchor", help="Read one ATX section by explicit HTML ID or heading slug; retains complete entry guidance")
    parser.add_argument("--revision", help="Require a matching package revision when reading; stale input fails closed")
    parser.add_argument("--match", choices=('all', 'any'), default='all', help="all preserves legacy AND search; any explicitly explores partial lexical matches")
    parser.add_argument("--offset", type=int, default=0, help="Result page offset; totalCount and nextOffset expose all matches")
    parser.add_argument("--type", choices=(*CATALOG_TYPES, *TYPE_ALIASES))
    parser.add_argument("--category")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--scope")
    parser.add_argument("--documents-root", type=Path, help="Physical workspace containing docs; runtime identity stays --project-root")
    output_format = parser.add_mutually_exclusive_group()
    output_format.add_argument("--compact", action="store_true", help="Reads may use shared-sources-v1, retaining complete entry guidance and metadata")
    output_format.add_argument("--pretty", action="store_true", help="Indented inline JSON for Human reading; same value as the default")
    args = parser.parse_args()
    try:
        if args.read_path:
            results = read_document(args.project_root, args.read_path, args.anchor, args.revision, args.documents_root)
        else:
            if args.anchor is not None or args.revision is not None:
                raise ValueError('--anchor and --revision require --read-path; batch selections carry their own values')
            if args.read_selections_file is not None:
                selections = json.loads(args.read_selections_file.read_text(encoding='utf-8'))
                results = read_selections(args.project_root, selections, args.documents_root)
            else:
                results = search(args.project_root, args.query, args.type, args.category, args.limit, args.scope, args.documents_root, args.match, args.offset)
        output = encode_result(results, compact=args.compact, pretty=args.pretty)
    except (OSError, TypeError, ValueError, ContractError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
