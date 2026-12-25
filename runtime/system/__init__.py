"""Operating-system seams of the runtime (layer 0).

`cache_bytecode` lives here, in the package's first module, so a script can call it before any other runtime
module is imported and every one of them, `system.portable` included, is then read from the bytecode cache.
"""
import os
import sys


def cache_bytecode() -> None:
    """Keep the compiled modules of plugin scripts in the runtime home cache, never in the plugin copy.

    Every CLI call starts a new interpreter, which otherwise compiles each imported module again. Scripts set
    `sys.dont_write_bytecode` before their first runtime import and call this right after it. Python's own
    settings win (PYTHONPYCACHEPREFIX, -B, PYTHONDONTWRITEBYTECODE). Until the runtime home exists, when it is a
    link, or when the private cache directory cannot be made, nothing is written, as before.
    """
    if sys.pycache_prefix is None:
        home = os.path.abspath(os.environ.get("AGENT_FACTORY_HOME") or os.path.join(os.path.expanduser("~"), ".agent-factory"))
        if os.path.islink(home) or not os.path.isdir(home):
            return
        prefix = home
        for part in ("cache", "pycache"):  # Private like every runtime directory; Python makes the ones below.
            prefix = os.path.join(prefix, part)
            try:
                os.mkdir(prefix, 0o700)
            except FileExistsError:
                pass
            except OSError:
                return
            if os.path.islink(prefix) or not os.path.isdir(prefix):
                return
        sys.pycache_prefix = prefix
    sys.dont_write_bytecode = bool(sys.flags.dont_write_bytecode)
