#!/usr/bin/env python3
"""Copy project Skill documents from docs/skills into .codex/skills and .claude/skills."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
# The logic lives in runtime/documents/ (unit P3); the other names stay importable from this script.
from documents.export import HOSTS, ROUTES, export_documents  # noqa: E402
from documents.packages import check_path, inventory  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Copy packages; default only previews.")
    args = parser.parse_args()
    try:
        result = export_documents(args.project_root, args.apply)
    except (OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"mode": "apply" if args.apply else "preview", "packages": result},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
