"""The loop engine: a Work task's lifecycle from acceptance to its end.

Moved from `scripts/loop.py` (refactoring unit P2); the script is now its CLI. The parts:

- `state`: the state machine's record (paths, save, public view, child status)
- `assignment`: role assignment and the two-phase dispatch of a child run
- `start`: accepting a loop and its first dispatch
- `reconcile`: advancing a loop from its children's results
- `commands`: Human and Main actions on a loop, and `execute`, the command entry point
- `handoff`: moving a loop to a new Work session
- `driver`: the background driver, its launch, restart and healing
- `client`: the exec child client (`AgentRuntime`)
- `failures`: failure classification of a stopped loop (no host needed)
- `host`: the namespace the functions above receive as `host`, and its public entry points

Callers use a host (`tasks.loop.host.populate` or `create`), never the modules' functions directly, so names
patched on the host are observed by the whole engine.
"""
