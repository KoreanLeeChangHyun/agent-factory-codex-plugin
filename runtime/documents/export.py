"""Copy project Skill documents from docs/skills into .codex/skills and .claude/skills."""

import filecmp
from pathlib import Path
import shutil

from documents.packages import check_path, inventory


ROUTES = {"skills": "skills"}
HOSTS = (".codex", ".claude")



def export_documents(root: Path, apply: bool = False) -> list[dict[str, str]]:
    """Preflight all packages before copying; never merge or overwrite a target."""
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"Expected project directory: {root}")
    plan = []
    for (source_type, destination_type), host in ((route, host) for route in ROUTES.items() for host in HOSTS):
        source_root = root / "docs" / source_type
        target_root = root / host / destination_type
        check_path(source_root, root)
        check_path(target_root, root)
        if target_root.exists() and not target_root.is_dir():
            raise ValueError(f"Expected directory: {target_root}")
        if not source_root.exists():
            continue
        if not source_root.is_dir():
            raise ValueError(f"Expected directory: {source_root}")
        for source in sorted(source_root.iterdir()):
            files = inventory(source, root)
            if files.get("SKILL.md") != "file":
                raise ValueError(f"Document package needs SKILL.md: {source}")
            target = target_root / source.name
            check_path(target, root)
            action = "copy"
            if target.exists():
                target_files = inventory(target, root)
                identical = files == target_files and all(
                    filecmp.cmp(source / name, target / name, shallow=False)
                    for name, kind in files.items() if kind == "file"
                )
                if not identical:
                    raise ValueError(f"Destination conflict (no files copied): {target}")
                action = "unchanged"
            plan.append({"source": str(source), "destination": str(target), "action": action})
    if apply:
        for entry in plan:
            if entry["action"] == "copy":
                target = Path(entry["destination"])
                check_path(target, root)
                target.parent.mkdir(parents=True, exist_ok=True)
                # copytree refuses a target that appeared after preflight.
                shutil.copytree(entry["source"], target)
                entry["action"] = "copied"
    return plan
