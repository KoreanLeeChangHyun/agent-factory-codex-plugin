"""Step progress an agent reports: Agent Factory's own progress tool, or a provider to-do list (Claude TodoWrite or
TaskCreate/TaskUpdate, Codex plan updates, Antigravity update_steps).

Only the agent's own list is counted: completed steps over all steps. A run whose agent keeps
no list reports no progress, never an estimate. The event also carries the list itself (`items`), which the chat shows
as Claude Code's task list (design-main-chat 29.2)."""
from __future__ import annotations

MAX_STEPS = 200
MAX_CURRENT_CHARACTERS = 160
MAX_ITEM_CHARACTERS = 300
COMPLETED = {"completed", "done"}
ACTIVE = {"in_progress", "inProgress", "in-progress"}


def _text(step, keys):
    value = next((step.get(key) for key in keys if isinstance(step.get(key), str) and step.get(key).strip()), None)
    return " ".join(value.split())[:MAX_ITEM_CHARACTERS] if value else None


def plan_progress(steps, *, text_keys=("activeForm", "content", "step", "title")):
    """A `plan.progress` event for a provider step list, or None when the list is unusable."""
    if not isinstance(steps, list) or not steps or len(steps) > MAX_STEPS:
        return None
    statuses = [step.get("status") if isinstance(step, dict) else None for step in steps]
    if not all(isinstance(status, str) for status in statuses):
        return None
    event = {"type": "plan.progress", "completed": sum(status in COMPLETED for status in statuses), "total": len(steps)}
    active = next((step for step, status in zip(steps, statuses, strict=False) if status in ACTIVE), None)
    text = next((active.get(key) for key in text_keys if isinstance(active, dict) and isinstance(active.get(key), str)
                 and active.get(key).strip()), None)
    if text:
        event["current"] = " ".join(text.split())[:MAX_CURRENT_CHARACTERS]
    items = []
    for step, status in zip(steps, statuses, strict=False):
        label = _text(step, ("content", "step", "title", "subject", "activeForm")) if isinstance(step, dict) else None
        if label is None:
            continue
        item = {"text": label, "status": "completed" if status in COMPLETED else "in_progress" if status in ACTIVE else "pending"}
        active_form = _text(step, ("activeForm",))
        if active_form and active_form != label:
            item["activeForm"] = active_form
        items.append(item)
    event["items"] = items
    return event


def first_line(text, limit=MAX_CURRENT_CHARACTERS):
    """The first non-empty line of agent commentary, bounded for a one-line status."""
    if not isinstance(text, str):
        return ""
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return line[:limit]
