"""The `exec.py extensions` arguments (design-main-chat 30). The command itself reads provider files and talks to provider
CLIs, so it lives in `adapters.extensions.inventory`; only its parser is here, beside the other execution commands."""
from __future__ import annotations

PROVIDERS = ("claude", "codex", "antigravity")


def add_parser(commands, add_project_argument) -> None:
    parser = commands.add_parser("extensions", help="Skills, MCP servers and hooks of the provider, read from its own configuration; "
                                                    "--mcp-server with --enabled switches a server there (design-main-chat 30)")
    add_project_argument(parser)
    parser.add_argument("--agent", help="The chat's agent; its provider and working folder are used")
    parser.add_argument("--provider", choices=PROVIDERS)
    parser.add_argument("--model")
    parser.add_argument("--working-directory", help="The folder the provider runs in (default: the agent's or the project)")
    parser.add_argument("--check", action="store_true", help="Connect to the MCP servers to report their status and tools")
    parser.add_argument("--mcp-server", help="One MCP server: with --enabled switch it, with --check check only it")
    parser.add_argument("--enabled", choices=("true", "false"))
    parser.add_argument("--codex")
    parser.add_argument("--claude", default="claude")
    parser.add_argument("--agy", default="agy")
