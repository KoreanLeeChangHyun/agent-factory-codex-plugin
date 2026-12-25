# `exec.py extensions` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

## `extensions`: Skills, MCP servers and hooks of the provider, read from its own configuration; --mcp-server with --enabled switches a server there (design-main-chat 30)
- `--project-root PROJECT_ROOT`
- `--runtime-home RUNTIME_HOME`
- `--project-id PROJECT_ID`
- `--agent AGENT`: The chat's agent; its provider and working folder are used
- `--provider {claude,codex,antigravity}`
- `--model MODEL`
- `--working-directory WORKING_DIRECTORY`: The folder the provider runs in (default: the agent's or the project)
- `--check`: Connect to the MCP servers to report their status and tools
- `--mcp-server MCP_SERVER`: One MCP server: with --enabled switch it, with --check check only it
- `--enabled {true,false}`
- `--codex CODEX`
- `--claude CLAUDE`
- `--agy AGY`
