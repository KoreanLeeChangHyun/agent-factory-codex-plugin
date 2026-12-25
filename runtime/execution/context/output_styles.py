"""Output styles for every provider (design-main-chat 31.2), as Claude Code has them.

The styles are Claude Code's: the built-in Default, Proactive, Concise, Explanatory and Learning, and custom Markdown files in
`.claude/output-styles` (from the working directory up to the repository root, the closest winning) and
`~/.claude/output-styles`. Claude applies a style itself (`--settings {"outputStyle": name}`); Codex and Antigravity have no
such feature, so the style's instructions follow the request in an `<agent-factory-output-style>` block. A chat that chose
no style uses Claude's `outputStyle` setting, so all three providers start from the same default.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from execution.context import input_references

DEFAULT = "default"
NAME = re.compile(r"^[A-Za-z0-9][\w .:-]{0,63}$")
# Claude Code's built-in styles as its documentation describes them (code.claude.com/docs/en/output-styles, 2026-12-21).
# Claude runs its own text; these instructions give Codex and Antigravity the same behaviour.
BUILTIN = {
    "Proactive": ("Starts work right away and makes reasonable assumptions instead of asking about routine decisions",
                  "Start working right away. Make reasonable assumptions instead of asking about routine decisions, and "
                  "state the assumptions you made. Do not switch to planning unless the user asks for a plan. Before "
                  "deleting data or changing shared or production systems, check with the user first."),
    "Concise": ("Leads with the result and leaves out preamble, narration and recaps",
                "Lead with the result. Leave out preamble, narration of what you are about to do, and recaps. Answer simple "
                "questions in one to three sentences. Keep errors, test failures, security warnings and confirmations "
                "of destructive actions complete."),
    "Explanatory": ("Adds short Insight blocks that explain the choices behind the code",
                    "While you work, add short educational insights about the choices behind the code you write or read, "
                    "specific to this codebase. Put each one in a block exactly like this:\n"
                    "`★ Insight ─────────────────────────────────────`\n[2-3 key points]\n"
                    "`─────────────────────────────────────────────────`"),
    "Learning": ("Explains its choices and leaves small pieces of code for you to write",
                 "Help the user learn while you work. Explain your choices with short Insight blocks (`★ Insight ─────`). "
                 "When a meaningful piece of code of 2-10 lines involves a design decision, do not write it yourself: add a "
                 "`TODO(human)` comment where it goes, then end your turn with a `● Learn by Doing` request that has three "
                 "parts - Context, Your Task and Guidance - and wait for the user to write it."),
}


def _style_file(path: Path, source: str) -> dict[str, Any] | None:
    text = input_references._read_text(path)
    if text is None:
        return None
    try:
        fields, body = input_references._frontmatter(text)
    except (ValueError, IndexError):  # A broken frontmatter loads the style under its file name (Claude Code).
        fields, body = {}, text
    name = (fields.get("name") or path.stem).strip()
    if not NAME.match(name):
        return None
    return {"name": name, **({"description": fields["description"][:300]} if fields.get("description") else {}),
            "source": source, "path": str(path), "keepCodingInstructions": fields.get("keep-coding-instructions", "").lower() == "true",
            "body": body.strip()}


def styles(project_root: Path, working_directory: Path | None = None, home: Path | None = None) -> list[dict[str, Any]]:
    """Every style the chat offers: Default, the built-in styles, then project and user styles (a closer folder wins)."""
    home = home or Path.home()
    found = [{"name": DEFAULT, "source": "builtin", "keepCodingInstructions": True}]
    found += [{"name": name, "description": description, "source": "builtin", "keepCodingInstructions": True}
              for name, (description, _) in BUILTIN.items()]
    folders = [(folder / ".claude" / "output-styles", "project")
               for folder in input_references._repository_chain(working_directory or project_root, project_root)]
    for folder, source in [*folders, (home / ".claude" / "output-styles", "user")]:
        if folder.is_dir():
            for path in sorted(folder.glob("*.md")):
                style = _style_file(path, source)
                if style:
                    found.append(style)
    unique: dict[str, dict[str, Any]] = {}
    for style in found:
        unique.setdefault(style["name"].lower(), style)
    return list(unique.values())


def find(name: str | None, project_root: Path, working_directory: Path | None = None, home: Path | None = None) -> dict[str, Any] | None:
    """The style of that name, its case ignored as `/output-style` ignores it; None for an unknown name."""
    if not name:
        return None
    return next((style for style in styles(project_root, working_directory, home) if style["name"].lower() == name.lower()), None)


def claude_setting(key: str, project_root: Path, home: Path | None = None) -> Any:
    """A Claude Code setting as Claude reads it: local project settings, then project settings, then user settings."""
    home = home or Path.home()
    for path in (project_root / ".claude" / "settings.local.json", project_root / ".claude" / "settings.json",
                 home / ".claude" / "settings.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8")).get(key)
        except (OSError, ValueError, AttributeError):
            continue
        if value is not None:
            return value
    return None


def default_style(project_root: Path, home: Path | None = None) -> str:
    value = claude_setting("outputStyle", project_root, home)
    return value if isinstance(value, str) and NAME.match(value) else DEFAULT


def capability(provider: str, project_root: Path, working_directory: Path | None = None, home: Path | None = None) -> dict[str, Any]:
    """`outputStyles` and `sessionRecap` of `exec.py capabilities` (design-main-chat 31.7)."""
    items = [{key: value for key, value in style.items() if key != "body"} for style in styles(project_root, working_directory, home)]
    native = provider == "claude"
    recap = claude_setting("awaySummaryEnabled", project_root, home)
    return {"outputStyles": {"items": items, "default": default_style(project_root, home), "application": "native" if native else "prompt",
                             **({} if native else {"reason": f"{provider} has no output styles; the style's instructions follow each request"})},
            "sessionRecap": {"supported": True, "auto": recap is not False}}


def validate(name: Any) -> str:
    if not isinstance(name, str) or not NAME.match(name):
        raise ValueError("An output style name is 1-64 letters, digits, spaces or . _ : -")
    return name


def claude_arguments(name: str | None) -> list[str]:
    """Claude applies the style itself; a chat that chose none keeps Claude's own setting."""
    return ["--settings", json.dumps({"outputStyle": name}, ensure_ascii=False)] if name else []


def prompt_block(name: str | None, project_root: Path, working_directory: Path | None = None, home: Path | None = None) -> str:
    """For a provider without output styles: the style's instructions after the request; empty for Default."""
    chosen = name or default_style(project_root, home)
    if chosen.lower() == DEFAULT:
        return ""
    style = find(chosen, project_root, working_directory, home)
    if style is None:
        return ""
    text = BUILTIN[style["name"]][1] if style["source"] == "builtin" else style.get("body", "")
    if not text.strip():
        return ""
    return ("\n\n<agent-factory-output-style name=\"" + style["name"] + "\">\nThe user chose this output style for your answers. "
            "Follow it in every answer of this conversation until it changes:\n" + text.strip() + "\n</agent-factory-output-style>\n")
