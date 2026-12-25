#!/usr/bin/env python3
"""Build a live catalog for Original, Refined, Progress and Lessons Learned project Documents."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
# The logic lives in runtime/documents/ (unit P3); the other names stay importable from this script.
from documents.catalog import (CATALOG_TYPES, CONTRACT_FILE, CONTRACT_ID, DIRECT_EXECUTION, MARKDOWN_LINK,  # noqa: E402
                               REFINED_CATEGORIES, REQUIRED_METADATA, SOURCES, TEXT_SUFFIXES, TYPE_ALIASES, body_store,
                               build_catalog, catalog_entry, contract_entry, document_metadata, lesson_entry, local_links,
                               read_frontmatter, read_lesson, read_yaml, task_ids, validate_metadata)
from documents.packages import check_path, inventory  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--documents-root", type=Path, help="Physical workspace containing docs; runtime identity stays --project-root")
    args = parser.parse_args()
    try:
        catalog = build_catalog(args.project_root, args.documents_root)
    except (OSError, TypeError, ValueError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
