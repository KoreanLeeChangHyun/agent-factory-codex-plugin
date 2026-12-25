# `messages.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `peers`: List your room's members with status; an owner also sees the other owners
- `--agent AGENT`: Whose team to list; defaults to the calling agent run

## `send`: Send a message to another agent of this project
Required: `--to TO`
One of: `--message` | `--message-file`
- `--message MESSAGE`: Message text
- `--message-file MESSAGE_FILE`: UTF-8 file holding the message text
- `--reply-to REPLY_TO`: Message id this answers
- `--actor {human}`: Required outside an agent run; an agent run never sends as the Human

## `post`: Post to your room (or an owner to the project room): every member receives it, and members named with @agent-id receive the full text
One of: `--message` | `--message-file`
- `--message MESSAGE`: Post text
- `--message-file MESSAGE_FILE`: UTF-8 file holding the post text
- `--room ROOM`: project for the project room (owners); otherwise a run posts to its own room
- `--actor {human}`: Required outside an agent run

## `reserve`: Owner: reserve one later start of yourself, to check back on work the user already gave you (one-time; at most 3 pending, 1 minute to 24 hours ahead)
Required: `--note NOTE`
One of: `--in` | `--at`
- `--in MINUTES`: Minutes from now
- `--at AT`: ISO 8601 time, such as 2026-11-11T15:30:00+09:00
- `--importance {high,normal,low}`: How closely the chat watches the time: high every 5 seconds, normal every 10, low every 30

## `reservations`: List your pending reservations
- `--room ROOM`: Outside an agent run: the owner's reservation room, owners-<agent id>
- `--all`: Also fired, skipped and cancelled ones

## `unreserve`: Cancel a pending reservation: an owner its own, the Human any
Required: `--id ID`
- `--room ROOM`: Outside an agent run: the owner's reservation room, owners-<agent id>
- `--actor {human}`: Required outside an agent run

## `reservation-done`: The chat only: record a reservation it started or let go
Required: `--room ROOM`, `--id ID`, `--status {fired,skipped}`
- `--actor {human}`: Required: only the Human's chat records this

## `owners`: Show the owner set an earlier version recorded: per chat its owners' numbers, labels and closed owners (read-only)

## `mention`: Human only: the @S003 mention written in one owner's chat to another owner; kept in both owners' direct conversation and queued as the named owner's next input
Required: `--agent AGENT`, `--to TO`
One of: `--message` | `--message-file`
- `--message MESSAGE`: Mention text
- `--message-file MESSAGE_FILE`: UTF-8 file holding the mention text
- `--message-id MESSAGE_ID`: The mention's message id (msg-…); the same id records and queues it once
- `--attachments-json ATTACHMENTS_JSON`: JSON list of attachments, as for chat_queue.py enqueue
- `--execution-json EXECUTION_JSON`: JSON object of execution options, as for chat_queue.py enqueue
- `--actor {human}`: Required: only the Human mentions

## `rooms`: Human only: list the project's rooms with entry counts

## `room`: Read a room: posts, claims, change notices and the direct messages kept there
- `--room ROOM`: project for the project room (owners); otherwise a run reads its own room. The Human names any room, an old owners' room (owners-<agent id>) included
- `--limit LIMIT`: Newest entries to show; 0 shows all

## `dms`: List an owner's one-to-one conversations with other owners, the newest first
- `--agent AGENT`: Outside an agent run: whose conversations; a run lists its own

## `dm`: Read the one-to-one conversation with another owner; write to it with send --to
Required: `--with AGENT_ID`
- `--agent AGENT`: Outside an agent run: whose side of the conversation; a run reads its own
- `--limit LIMIT`: Newest entries to show; 0 shows all

## `claim`: Owner: claim files or directories you or your helpers are about to change; an overlap with another owner's claim is reported to both at once
Required: `--paths PATHS`, `--intent INTENT`

## `release`: Owner: release your claims when that work is done
One of: `--claim` | `--all`
- `--claim CLAIM`: Claim id to release (repeat for several)
- `--all`: Release every claim you hold
- `--actor {human}`: Required outside an agent run

## `change`: Owner: announce a finished change other owners may depend on (an interface, message format or shared file)
Required: `--paths PATHS`
One of: `--message` | `--message-file`
- `--message MESSAGE`: What changed and what others must adapt
- `--message-file MESSAGE_FILE`: UTF-8 file holding the notice

## `status`: Owner: the project status board, per working owner its working helpers and claims

## `inbox`: Read messages addressed to the calling agent; shown messages count as delivered
- `--agent AGENT`: Outside an agent run: whose inbox to view (read-only)
- `--all`: Include messages already delivered
- `--peek`: Show without marking them delivered
