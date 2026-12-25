#!/usr/bin/env python3
"""Synchronize selected project Skill hosts from the authoritative docs/skills source."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
# The logic lives in runtime/documents/ (unit P3); the other names stay importable from this script.
from documents.packages import check_path, inventory  # noqa: E402
from documents.sync import (HOST_DIRECTORIES, HOSTS, atomic_write, backup_reconciliation, check,  # noqa: E402
                            classify_file, digest, document_state, freeze_source, host_snapshot, locked, plan_identity,
                            read_batch, read_manifest, revision, snapshot, status, sync, sync_directory, sync_host,
                            unique_object, validate_manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--host", action="append", choices=HOSTS,
                        help="Synchronize only this host; repeat to select multiple hosts (default: all hosts).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reconcile", action="store_true",
                      help="Back up conflicting or interrupted output, then rebuild it from docs/skills.")
    mode.add_argument("--check", action="store_true",
                      help="Report hosts that differ from docs/skills; exit 1 when any differs. Changes nothing.")
    mode.add_argument("--status", action="store_true",
                      help="Read-only file diagnoses, host revisions, recovery state and a guarded plan ID.")
    parser.add_argument("--expect-plan", help="Apply only if source, selected hosts and observed target state still match this status plan ID.")
    args = parser.parse_args()
    hosts = tuple(dict.fromkeys(args.host)) if args.host else HOSTS
    try:
        if args.status:
            print(json.dumps(status(args.project_root, hosts=hosts), ensure_ascii=False))
            return 0
        if args.check:
            drift, errors = check(args.project_root, hosts=hosts)
            print(json.dumps({"hosts": list(hosts), "outdated": drift, "errors": errors}, ensure_ascii=False))
            return 1 if drift or errors else 0
        operations = sync(args.project_root, reconcile=args.reconcile, hosts=hosts, expect_plan=args.expect_plan)
        print(json.dumps({"changes": operations}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
