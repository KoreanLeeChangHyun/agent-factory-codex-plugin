"""Old import names of modules a directory move placed in a sub-package (design-workspace-architecture, D2 and D4).

A package calls `alias(__name__, {"history": "tasks.records.history"})` in its `__init__.py`. Importing the old name
(`from tasks import history`, `import tasks.history`, `from tasks.history import delete`) then loads the new module and
binds the very same module object under the old name, so patches and identity checks see one module. Nothing is
imported until an old name is used.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
from typing import Mapping


# The import system needs only these methods; `importlib.abc` is not subclassed because importing it loads
# `importlib.resources` (about 14 ms on every CLI start, performance D1).
class _Loader:
    def __init__(self, target: str):
        self.target = target

    def create_module(self, spec):
        return importlib.import_module(self.target)

    def exec_module(self, module) -> None:
        """The target module ran when it was imported under its own name."""


class _Finder:
    def __init__(self, names: Mapping[str, str]):
        self.names = dict(names)

    def find_spec(self, fullname, path=None, target=None):
        moved = self.names.get(fullname)
        if moved is None:
            return None
        return importlib.util.spec_from_loader(fullname, _Loader(moved))


def alias(package: str, names: Mapping[str, str]) -> None:
    """Resolve `package.<old>` to the module named by `names[<old>]`."""
    sys.meta_path.insert(0, _Finder({f"{package}.{old}": new for old, new in names.items()}))
