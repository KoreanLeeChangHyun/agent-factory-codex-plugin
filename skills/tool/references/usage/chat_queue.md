# `chat_queue.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `enqueue`: Accept one chat input for an agent (idempotent by its dispatchId); it waits until a run takes it
Required: `--agent AGENT`, `--input-json INPUT_JSON`

## `withdraw`: Withdraw an input still waiting for an agent, or dismiss one whose start failed
Required: `--agent AGENT`, `--item-id ITEM_ID`
- `--expected-revision EXPECTED_REVISION`: Refuse when the input changed since the screen showed it

## `promote`: Put an input still waiting for an agent ahead of its other waiting inputs; it leaves first with the next batch
Required: `--agent AGENT`, `--item-id ITEM_ID`

## `queue`: An agent's queue: listed inputs with canWithdraw, why they wait and the batch that leaves next
Required: `--agent AGENT`

## `take`: Freeze the batch that may leave now under one dispatch id for exec.py send --dispatch-id
Required: `--agent AGENT`
- `--answer`: Send the waiting inputs as the answer to the open decision

## `enqueue-take`: Accept chat inputs for an agent in order (as enqueue), then take the batch that may leave now (as take)
Required: `--agent AGENT`
- `--answer`: Send the waiting inputs as the answer to the open decision
- `--input-json INPUT_JSON`: One input as for enqueue; repeat for several, recorded in order before the take

## `start-failed`: Record that a batch's send failed before any run took it
Required: `--agent AGENT`, `--dispatch-id DISPATCH_ID`, `--code CODE`
- `--message MESSAGE`: The refusal's message

## `requests`: Every input whose request has not ended: stage, next actor, reason and stall
