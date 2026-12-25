#!/usr/bin/env python3
"""The queue ledger: every chat input of an owner or helper waits here until a run takes it.

The ledger is `owners.queue.sends`; its file keeps the name earlier versions gave it.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from execution.cli import JsonArgumentParser, add_project_argument
from storage.errors import ContractError
from storage.files import emit, error_document
from owners.queue import sends as queue_sends
from runs import actions as run_actions
from storage import paths as runtime_paths

# The queue ledger's commands (unit P10): every chat input waits in the ledger.
LEDGER_COMMANDS = {
    "enqueue": "Accept one chat input for an agent (idempotent by its dispatchId); it waits until a run takes it",
    "withdraw": "Withdraw an input still waiting for an agent, or dismiss one whose start failed",
    # The Human's "send now" on a waiting message (2026-12-08 interview answer 3): it leaves first once the run stops.
    "promote": "Put an input still waiting for an agent ahead of its other waiting inputs; it leaves first with the next batch",
    "queue": "An agent's queue: listed inputs with canWithdraw, why they wait and the batch that leaves next",
    "take": "Freeze the batch that may leave now under one dispatch id for exec.py send --dispatch-id",
    # One process for a send instead of `enqueue` then `take` (unit 30; E11 measured about 160 ms for the two processes).
    "enqueue-take": "Accept chat inputs for an agent in order (as enqueue), then take the batch that may leave now (as take)",
    "start-failed": "Record that a batch's send failed before any run took it",
    "requests": "Every input whose request has not ended: stage, next actor, reason and stall",
}


def build_parser():
    parser = JsonArgumentParser(prog="chat_queue.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in LEDGER_COMMANDS.items():
        p = commands.add_parser(name, help=text)
        add_project_argument(p)
        if name != "requests":
            p.add_argument("--agent", required=True, help="Agent whose run carries the input")
        if name == "enqueue":
            p.add_argument("--input-json", required=True,
                           help='{"dispatchId": "...", "text": "...", "messageId"?, "attachments"?: [], "execution"?: {}}')
        if name in {"withdraw", "promote"}:
            p.add_argument("--item-id", required=True, help="The input's dispatchId or messageId")
        if name == "withdraw":
            p.add_argument("--expected-revision", type=int, help="Refuse when the input changed since the screen showed it")
        if name in {"take", "enqueue-take"}:
            p.add_argument("--answer", action="store_true", help="Send the waiting inputs as the answer to the open decision")
        if name == "enqueue-take":
            p.add_argument("--input-json", action="append", default=[], dest="inputs_json", metavar="INPUT_JSON",
                           help="One input as for enqueue; repeat for several, recorded in order before the take")
        if name == "start-failed":
            p.add_argument("--dispatch-id", required=True)
            p.add_argument("--code", required=True, help="The refusal's error code")
            p.add_argument("--message", default="", help="The refusal's message")
    return parser


def ledger_command(args):
    """Run one queue-ledger command; changed snapshots are published before the document is returned."""
    binding = runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
    if not binding["registered"]:
        raise ContractError("project_uninitialized", "Initialize the managed project first")
    agents_root = Path(binding["agentsRoot"])
    if args.command == "requests":
        return {"kind": "queue-requests", "requests": queue_sends.requests(Path(binding["runtimeRoot"]), agents_root) or []}
    ledger = queue_sends.Ledger(queue_sends.database_path(args.project_root, runtime_home=args.runtime_home,
                                                          project_id=args.project_id))
    try:
        if args.command == "enqueue":
            result = {"kind": "queue-input", **ledger.enqueue(args.agent, json.loads(args.input_json))}
        elif args.command == "withdraw":
            result = {"kind": "queue-input", **ledger.withdraw(args.agent, args.item_id,
                                                                expected_revision=args.expected_revision)}
        elif args.command == "promote":
            result = {"kind": "queue-input", **ledger.promote(args.agent, args.item_id)}
        elif args.command == "start-failed":
            result = {"kind": "queue-start-failed", **ledger.start_failed(args.agent, args.dispatch_id, args.code, args.message)}
        elif args.command == "enqueue-take":
            result = enqueue_take(ledger, agents_root, args)
        else:
            queue_sends.require_agent(args.agent)
            agent = run_actions.load(agents_root, args.agent)
            if args.command == "take":
                result = {"kind": "queue-batch", **ledger.take(args.agent, agent, answer=args.answer)}
            else:
                result = {"kind": "queue", "agentId": args.agent, **ledger.view(args.agent, agent)}
    finally:
        ledger.close()
    if args.command != "queue":
        from screen import publish as screen_publish
        screen_publish.publish_quietly(args.project_root)
    return result


def enqueue_take(ledger, agents_root, args):
    """`enqueue` for each input in order, then `take`, on one ledger connection. The document is `take`'s batch plus
    `enqueued`, each input as `enqueue` returns it. A refused input ends the command with its refusal before the take;
    the inputs recorded before it stay recorded (enqueue is idempotent by dispatchId, so a retry records them once)."""
    queue_sends.require_agent(args.agent)
    enqueued = []
    try:
        for value in args.inputs_json:
            enqueued.append(ledger.enqueue(args.agent, json.loads(value)))
    except (ContractError, ValueError):
        if enqueued:  # The inputs recorded before the refusal are on the screen too.
            from screen import publish as screen_publish
            screen_publish.publish_quietly(args.project_root)
        raise
    batch = ledger.take(args.agent, run_actions.load(agents_root, args.agent), answer=args.answer)
    return {"kind": "queue-batch", **batch, "enqueued": enqueued}


def main(argv=None):
    try:
        emit(ledger_command(build_parser().parse_args(argv)))
        return 0
    except ContractError as error:
        emit(error_document(error.code, error.message))
        return 2
    except (OSError, ValueError, KeyError, TypeError) as error:
        emit(error_document("chat_queue_input_invalid", str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
