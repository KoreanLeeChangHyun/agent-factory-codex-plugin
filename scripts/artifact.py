#!/usr/bin/env python3
"""Versioned artifacts: standalone deliverables the chat shows beside the conversation.

Make one with `create` when you hand the user an HTML page, document, diagram, chart or data table, image or code
file, and add a version with `update` each time you revise it. Every version is a new file
`docs/artifact/<domain>/<topic>__v<N>.<ext>`; nothing is overwritten. The record (versions and authors, the source
conversation, comments) stays in project runtime storage. `list` also shows docs/artifact files that have no record.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from execution.cli import JsonArgumentParser, add_project_argument  # noqa: E402
from documents import artifacts  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage import team_messages  # noqa: E402
from storage.artifacts import DOMAINS  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import emit, error_document, resolve_project_root  # noqa: E402

WRITERS = ("create", "update", "comment", "resolve", "export")


def _content(command) -> None:
    content = command.add_mutually_exclusive_group(required=True)
    content.add_argument("--content", help="The full UTF-8 text of this version (HTML, Markdown, SVG, CSV/JSON, code)")
    content.add_argument("--content-file", type=Path, help="A file whose bytes become this version (copied)")
    content.add_argument("--from-file", type=Path,
                         help="An existing file to deliver; a flat docs/artifact file becomes v1 as it is, others are copied")


def build_parser():
    parser = JsonArgumentParser(prog="artifact.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Deliver a new artifact as v1; the chat opens it beside the conversation")
    add_project_argument(create)
    create.add_argument("--title", required=True, help="Short title shown in the panel and the artifact list")
    create.add_argument("--type", choices=artifacts.TYPES,
                        help="html, markdown, svg, image, diagram (Archify JSON), data (CSV/JSON table or chart spec), code or text; "
                             "inferred from --from-file")
    create.add_argument("--domain", choices=DOMAINS, help="Artifact domain; defaults from the type (html→interactive, markdown→output, …)")
    create.add_argument("--topic", help="File name stem; defaults to the title")
    create.add_argument("--ext", help="File extension, required for code (for example .py)")
    _content(create)
    create.add_argument("--note", help="One line about this version")
    create.add_argument("--actor", choices=("human",), help="Required outside an agent run; the user is the author")
    update = commands.add_parser("update", help="Add a new version of an artifact; earlier versions stay")
    add_project_argument(update)
    update.add_argument("--id", required=True, help="Artifact id (art-…)")
    _content(update)
    update.add_argument("--note", help="One line about what changed")
    update.add_argument("--resolves", action="append", default=[], help="Comment id (cmt-…) this version answers; repeatable")
    update.add_argument("--actor", choices=("human",), help="Required outside an agent run; the user is the author")
    listing = commands.add_parser("list", help="List the project's artifacts: records and plain docs/artifact files, newest first")
    add_project_argument(listing)
    listing.add_argument("--query", help="Words that must all appear in the title, id or path")
    listing.add_argument("--type", choices=(*artifacts.TYPES, "file"))
    listing.add_argument("--domain", choices=DOMAINS)
    listing.add_argument("--agent", help="Only artifacts made in this agent's or owner's conversation")
    listing.add_argument("--records-only", action="store_true", help="Leave out docs/artifact files without a record")
    listing.add_argument("--limit", type=int, help="At most this many rows; `total` still counts every match")
    show = commands.add_parser("show", help="Read one artifact: record, chosen version and, for text types, its content")
    add_project_argument(show)
    show.add_argument("--id", required=True, help="Artifact id (art-…) or a plain file id (file:<domain>/<name>) from list")
    show.add_argument("--version", type=int, help="Version number; the latest by default")
    show.add_argument("--content", action="store_true", help="Include the text of text-type versions")
    comment = commands.add_parser("comment", help="Comment on part of a version; returns the request for the source conversation's owner")
    add_project_argument(comment)
    comment.add_argument("--id", required=True)
    comment.add_argument("--version", type=int, help="Version the comment is about; the latest by default")
    comment.add_argument("--text", required=True, help="What should change")
    comment.add_argument("--excerpt", help="The selected text or element the comment is about")
    comment.add_argument("--selector", help="Where the excerpt is (line range or element path)")
    comment.add_argument("--actor", choices=("human",), help="Required outside an agent run")
    resolve = commands.add_parser("resolve", help="Mark a comment resolved (or open again)")
    add_project_argument(resolve)
    resolve.add_argument("--id", required=True)
    resolve.add_argument("--comment", required=True, help="Comment id (cmt-…)")
    resolve.add_argument("--reopen", action="store_true", help="Open a resolved comment again")
    resolve.add_argument("--actor", choices=("human",), help="Required outside an agent run")
    export = commands.add_parser("export", help="Copy one version to a new file; existing files are never replaced")
    add_project_argument(export)
    export.add_argument("--id", required=True)
    export.add_argument("--version", type=int, help="Version number; the latest by default")
    export.add_argument("--output", type=Path, required=True,
                        help="New file path; inside docs/artifact it must be docs/artifact/<domain>/<name>")
    export.add_argument("--actor", choices=("human",), help="Required outside an agent run")
    return parser


def _payload(args, project_root: Path) -> tuple[bytes | None, Path | None]:
    if getattr(args, "content", None) is not None:
        return args.content.encode("utf-8"), None
    if getattr(args, "content_file", None) is not None:
        try:
            return args.content_file.read_bytes(), None
        except OSError as error:
            raise ContractError("artifact_source_unreadable", f"cannot read {args.content_file}") from error
    source = getattr(args, "from_file", None)
    if source is None:
        return None, None
    source = source if source.is_absolute() else project_root / source
    if not source.is_file():
        raise ContractError("artifact_source_missing", f"{source} is not a file")
    return None, source


def run(args) -> dict:
    project_root = resolve_project_root(args.project_root)
    binding = runtime_paths.resolve(project_root, home=args.runtime_home, project_id=args.project_id)
    if not binding["registered"]:
        raise ContractError("project_uninitialized", "project has no registered runtime")
    runtime_root, agents_root = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])
    identity = team_messages.caller(agents_root)
    if args.command in WRITERS:
        team_messages.act_as(identity, getattr(args, "actor", None), args.command)
    writer = artifacts.author(identity, agents_root)
    if args.command == "create":
        content, source = _payload(args, project_root)
        record = artifacts.create(runtime_root, project_root, writer, title=args.title, kind=args.type, domain=args.domain,
                                  topic=args.topic, extension=args.ext, content=content, source=source, note=args.note)
        return {"kind": "artifact-result", "artifact": record, "version": record["versions"][-1]}
    if args.command == "update":
        content, source = _payload(args, project_root)
        artifact_id = artifacts.adopt(runtime_root, project_root, writer, args.id)
        record = artifacts.update(runtime_root, project_root, writer, artifact_id, content=content, source=source,
                                  note=args.note, resolves=args.resolves)
        return {"kind": "artifact-result", "artifact": record, "version": record["versions"][-1]}
    if args.command == "list":
        return {"kind": "artifact-list", **artifacts.listing(runtime_root, project_root, query=args.query, kind=args.type,
                                                             domain=args.domain, agent=args.agent,
                                                             records_only=args.records_only, limit=args.limit)}
    if args.command == "show":
        return {"kind": "artifact-show", **artifacts.show(runtime_root, project_root, args.id, args.version, args.content)}
    if args.command == "comment":
        # A plain docs/artifact file gets its record on the first comment or edit, keeping its files as versions.
        artifact_id = artifacts.adopt(runtime_root, project_root, writer, args.id)
        return {"kind": "artifact-comment", **artifacts.comment(runtime_root, writer, artifact_id, version=args.version,
                                                                text=args.text, excerpt=args.excerpt, selector=args.selector)}
    if args.command == "resolve":
        return {"kind": "artifact-result", "artifact": artifacts.resolve(runtime_root, writer, args.id, args.comment, args.reopen)}
    return {"kind": "artifact-export", **artifacts.export(runtime_root, project_root, args.id, args.version, args.output)}


def main(argv=None):
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        value = run(args)
    except ContractError as error:
        emit(error_document(error.code, error.message))
        return 1
    except (OSError, ValueError) as error:
        emit(error_document("artifact_failed", str(error)))
        return 1
    emit({"schemaVersion": team_messages.SCHEMA_VERSION, "ok": True, **value})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
