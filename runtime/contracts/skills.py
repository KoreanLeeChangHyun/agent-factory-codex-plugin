"""Agent Factory's public Skills under `<plugin-root>/skills/`: one list that every provider prompt binds.

Adding a Skill directory needs only this tuple; prompts for Codex development runs, Claude and Antigravity read it.
"""
PUBLIC_SKILLS = ("agent", "convention", "document", "structure", "tool")
