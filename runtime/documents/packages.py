"""Safe paths and file inventories of Document packages."""

from pathlib import Path


def check_path(path: Path, root: Path) -> None:
    """Reject symlinks, including dangling links and linked parent directories."""
    for item in (path, *path.parents):
        if item == root:
            break
        if item.is_symlink():
            raise ValueError(f"Symlinks are not supported: {item}")
        if item != path and item.exists() and not item.is_dir():
            raise ValueError(f"Expected directory: {item}")


def inventory(path: Path, root: Path) -> dict[str, str]:
    check_path(path, root)
    if not path.is_dir():
        raise ValueError(f"Expected package directory: {path}")
    entries = {}
    for child in sorted(path.rglob("*")):
        check_path(child, root)
        if not child.is_dir() and not child.is_file():
            raise ValueError(f"Unsupported file: {child}")
        entries[child.relative_to(path).as_posix()] = "dir" if child.is_dir() else "file"
    return entries
