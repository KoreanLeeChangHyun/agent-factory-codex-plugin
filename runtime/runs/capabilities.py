"""The `capabilities` command: provider capabilities plus the runtime features hosts may rely on."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any


def describe(runtime, args: argparse.Namespace) -> dict[str, Any]:
    """Return the capability document for the selected provider and, with --agent, its session."""
    session = None
    if args.agent:
        session = runtime.load_session(runtime.resolve_project_root(args.project_root), args.agent)
    provider = runtime.adapters.provider_for(args.model, args.provider, {**session, "sessionId": None} if session else None)
    executable = (args.codex or (session or {}).get("codex") or "codex") if provider == "codex" else runtime.adapters.adapter(provider).executable(args, session)
    capabilities = dict(runtime.adapters.adapter(provider).inspect_capabilities(executable))
    # Provider-independent runtime features. Hosts pass --work-profile and give per-class failure
    # guidance only when reported; `pendingLessons` marks runs that complete with unsaved captures.
    # `responseContract` is the newest Work response contract this runtime creates runs under
    # (2: receipt fields in the structured final output); `revisionLimitPause` marks loops whose
    # public state carries the structured `pause` a Human decides on.
    # `workIsolation`: Main runs accept --work-isolation on|off and loops inherit it.
    # `restrictedWorkProfiles`: --work-profile also accepts explore and scribe; the name is historical, they limit no permissions.
    # `designerWorkProfile`: --work-profile also accepts designer, which makes images and runs only on OpenAI or Google models.
    # Work-area domains were removed (Human decision 2026-11-05): `taskDomain`, `projectDomains` and
    # `domainMembership` are no longer advertised, so hosts send no domain guidance.
    # `modelRecommendation`: allocation `taskType` plus loop start --model-catalog-file records a detected-model recommendation.
    # `providerHandoff`: loop.py handoff moves the current Work task to a new linked session on another provider/model.
    # `delegationGuidance`: the orchestrate route instruction is the complete delegation-mode guidance; hosts add only
    # Human-selected settings (models, permissions, Work isolation) and no delegation rules of their own.
    for operation in ("submit", "send"):
        capabilities[operation] = {**capabilities[operation], "workProfile": True, "restrictedWorkProfiles": True, "designerWorkProfile": True, "roleDirectExceptions": True,
                                   "taskAllocation": True, "failureClass": True,
                                   "modelRecommendation": True, "providerHandoff": True, "delegationGuidance": True,
                                   # `providerMigration`: exec.py migrate moves an idle Main conversation to another provider.
                                   "providerMigration": True,
                                   "pendingLessons": True, "documentContext": True,
                                   # `roleModelCandidates`: --agent-models captures role settings with the
                                   # Main run; loop.py start resolves a role's candidates with a stated reason.
                                   "roleModelCandidates": True, "intentUnderstanding": True,
                                   "responseContract": runtime.receipt_contracts.RESPONSE_CONTRACTS[-1],
                                   "revisionLimitPause": True, "taskWorkspaces": True,
                                   "workIsolation": True}
    # `compact`: exec.py compact-conversation compacts an idle session of this provider: in place or, without that,
    # by continuing from a summary; whether it takes `--instructions`, shows its summary and compacts automatically,
    # with the reason for each part it cannot do. `context.window`: whether the provider reports its context window
    # (design-main-chat 28.6).
    from adapters import adapter
    from execution.conversation import compaction
    compact = compaction.capability(provider, adapter)
    capabilities["context"] = compact.pop("context")
    capabilities["compact"] = compact
    # `permissions`: Claude Code permission modes, per-tool approval cards and plan review this provider's chat path
    # supports, with the reason for each unsupported part (design-main-chat 26.3); submit/send accept --permission-mode.
    from execution.providers import permissions
    capabilities["permissions"] = permissions.capability(provider, capabilities["submit"].get("plan", True) is True)
    if session is not None and permissions.normalize_mode(session.get("permissionMode")):
        capabilities["permissionMode"] = session["permissionMode"]
    # `input`: the provider's Skills and custom commands for the composer's / menu, @ file references and the provider's
    # image limits (design-main-chat 27.6); the runtime expands them for every provider when a run starts.
    from execution.context import input_references
    capabilities["input"] = input_references.capability(provider, runtime.resolve_project_root(args.project_root))
    # `extensions`: exec.py extensions lists this provider's Skills, MCP servers and hooks from its own configuration and
    # switches MCP servers there; `hookRuns` is false where the provider reports no hook runs (design-main-chat 30.3).
    capabilities["extensions"] = {"skills": True, "mcp": True, "hooks": True, "hookRuns": provider != "antigravity",
                                  "mcpApproval": provider != "antigravity"}
    # `outputStyles`, `sessionRecap`, `sideQuestions`: Claude Code's output styles, recap and /btw for every provider
    # (design-main-chat 31.7); submit/send accept --output-style and exec.py side-question answers /btw and /recap.
    from execution.context import output_styles
    from adapters import side_questions
    working = (session or {}).get("workingDirectory")
    capabilities.update(output_styles.capability(provider, runtime.resolve_project_root(args.project_root), Path(working) if working else None))
    capabilities["sideQuestions"] = {"supported": True, "mode": side_questions.mode(provider, session or {})}
    # `review`: exec.py changes --hunks/--review keeps or takes back one run's change to a file or hunk, and loop.py
    # workspace merges or discards an owner's isolated helper worktree (design-main-chat 29.6, 29.7); every provider.
    capabilities["review"] = {"changes": True, "hunks": True, "helperWorktrees": True}
    if session is not None and session.get("sessionId"):
        # A started conversation keeps its provider; hosts can mark models on other providers.
        capabilities["send"] = {**capabilities["send"], "sessionProvider": session.get("provider", "codex")}
    if session is not None and "executionPolicy" in session:
        capabilities["executionMode"] = (
            "bypass"
            if session.get("humanApprovalPolicy") == "bypass"
            else runtime.execution_policy.session_policy(session)["sandboxPolicy"]["type"]
        )
    return capabilities
