"""The execution layer. Modules moved into sub-packages keep their old import names (D5, unit P5).

`handoff` moved to its owning layer `runs`; the Codex native image generation moved into the Codex transport.
"""
from system.moved import alias

alias(__name__, {
    "compaction": "execution.conversation.compaction",
    "checkpoints": "execution.conversation.checkpoints",
    "conversation_fork": "execution.conversation.fork",
    "document_context": "execution.context.documents",
    "team_context": "execution.context.team",
    "experience": "execution.context.experience",
    "lessons": "execution.context.lessons",
    "tool_catalog": "execution.tools.catalog",
    "tool_server": "execution.tools.server",
    "tool_server_launch": "execution.tools.launch",
    "test_environment": "execution.testing.environment",
    "test_harness": "execution.testing.harness",
    "provider_migration": "execution.providers.migration",
    "image_generation": "adapters.codex.transport.images",
    "handoff": "runs.handoff",
})
