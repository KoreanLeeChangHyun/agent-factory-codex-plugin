"""The Agent Factory tools tree (`<home>/tools`): its layout and its one writer (refactoring unit P15, K25).

The tree holds the software the runtime uses, installed without administrator rights:
- the managed environment: Python, Git, Node.js with npm and PyYAML in one conda-forge environment made by a
  pinned micromamba (`bin/`, `env/`, `mamba/`, `install.log`);
- the test tools: Node.js, Playwright and its Chromium (`testing/`, `browsers/`).

Every write into the tree goes through this module. The extension keeps only the bootstrap: the first managed
environment, before a plugin can run. Both sides take the same `.install.lock`, so one install runs at a time.
Nothing is borrowed from other projects or shared caches, so every machine gets the same pinned set.

This is layer 0 (`system`): it imports no runtime storage. Callers pass the Agent Factory home or the tools root,
and failures are `ToolError` with a code, which callers turn into their own error documents.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
import platform as platform_module
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.request import urlopen
import zipfile

from system import portable

MICROMAMBA_RELEASE = "2.10.0-0"
# Release asset and SHA-256 published with micromamba 2.10.0-0, per platform and architecture (Node.js names,
# the same table as the extension's bootstrap).
MICROMAMBA_ASSETS = {
    "linux-x64": ("micromamba-linux-64", "701f39c06f8e6a670a0e186c8479b9e5c0502a2f0cda6cef65d83bdd2875e8bd"),
    "linux-arm64": ("micromamba-linux-aarch64", "3bb56786e21b9b24024f599fe9185b4a59dc3f9f59937a42311ee583adbbb23c"),
    "darwin-x64": ("micromamba-osx-64", "8421462a1ef1df9f7acd114f9e2a24c1332ce4f4e29f44465b4acb44e2755172"),
    "darwin-arm64": ("micromamba-osx-arm64", "c547639f5caf742236641c362746abb4a3505774753ecd08fe341643670c4c01"),
    "win32-x64": ("micromamba-win-64", "f8b4284bd4eb1134122eaf93b3ea6c7be567e596de5829e1a6f478e34e41974a"),
}
# The packages of the managed environment; minor updates within these lines are accepted.
MANAGED_PACKAGES = ("python=3.12", "git", "nodejs=22", "pyyaml")
NODE_VERSION = "24.21.0"
PLAYWRIGHT_VERSION = "1.61.1"
INSTALL_LOCK = ".install.lock"
# A lock older than the install timeout belongs to a dead process (same rule as the bootstrap).
INSTALL_TIMEOUT = 1800
STALE_LOCK = 1900
# Certificate bundles Linux distributions install; macOS has /etc/ssl/cert.pem and Windows uses its own store.
SYSTEM_CA_BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/ca-bundle.pem", "/etc/ssl/cert.pem")
ARCHITECTURES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def root(home) -> Path:
    return Path(home) / "tools"


def architecture() -> str | None:
    return ARCHITECTURES.get(platform_module.machine().lower())


def software_paths(tools: Path, platform: str = sys.platform) -> dict[str, Path]:
    """Where each managed executable lives once the environment exists."""
    env = Path(tools) / "env"
    if platform == "win32":
        return {"python": env / "python.exe", "git": env / "Library" / "bin" / "git.exe", "node": env / "node.exe", "npm": env / "npm.cmd"}
    return {"python": env / "bin" / "python3", "git": env / "bin" / "git", "node": env / "bin" / "node", "npm": env / "bin" / "npm"}


def existing_software(tools: Path, platform: str = sys.platform) -> dict[str, Path]:
    """The managed executables that exist now; missing ones are left out so detection falls through."""
    return {name: path for name, path in software_paths(tools, platform).items() if path.exists()}


def software_complete(tools: Path, platform: str = sys.platform) -> bool:
    """The environment is installed in one step, so any gap means a repair."""
    return all(path.exists() for path in software_paths(tools, platform).values())


def testing_paths(tools: Path) -> dict[str, Path]:
    """The test tools' places: the Node.js and Playwright under `testing/`, the browsers beside them."""
    testing = Path(tools) / "testing"
    return {"testing": testing, "node": testing / "node", "playwright": testing / "node_modules" / "playwright",
            "browsers": Path(tools) / "browsers"}


def status(tools: Path, platform: str = sys.platform) -> dict:
    """What the tree holds now; read-only."""
    tools = Path(tools)
    software = {name: {"path": str(path), "available": path.exists()} for name, path in software_paths(tools, platform).items()}
    testing = {name: {"path": str(path), "available": path.exists()} for name, path in testing_paths(tools).items() if name != "testing"}
    return {"schemaVersion": 1, "kind": "managed-tools", "root": str(tools), "micromambaRelease": MICROMAMBA_RELEASE,
            "packages": list(MANAGED_PACKAGES), "software": software, "complete": all(item["available"] for item in software.values()),
            "testTools": testing, "installing": (tools / INSTALL_LOCK).exists()}


def make_directory(path: Path) -> Path:
    """Create a private directory chain inside the tree; a symlink in its place is refused."""
    path = Path(path)
    if path.is_symlink():
        raise ToolError("tools_path_unsafe", f"The tools folder must not be a symbolic link: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextlib.contextmanager
def install_lock(tools: Path):
    """One managed install at a time across windows and processes (the bootstrap uses the same file)."""
    lock = Path(tools) / INSTALL_LOCK
    for _ in range(2):
        try:
            descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL | portable.O_NOFOLLOW, 0o600)
        except FileExistsError:
            if time.time() - lock.stat().st_mtime < STALE_LOCK:
                raise ToolError("tools_install_busy", "Another window is installing the Agent Factory tools.") from None
            lock.unlink(missing_ok=True)
            continue
        with os.fdopen(descriptor, "w") as handle:
            handle.write(str(os.getpid()))
        break
    else:
        raise ToolError("tools_install_busy", "Another window is installing the Agent Factory tools.")
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


@contextlib.contextmanager
def testing_lock(tools: Path):
    """Test tool setups wait for each other; the second then finds the tools ready."""
    testing = make_directory(testing_paths(tools)["testing"])
    lock = testing / ".setup.lock"
    if lock.is_symlink():
        raise ToolError("tools_path_unsafe", "The test tools lock must not be a symbolic link")
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | portable.O_NOFOLLOW, 0o600)
    try:
        portable.lock_descriptor(descriptor)
        yield testing
    finally:
        if portable.WINDOWS:
            with contextlib.suppress(OSError):
                portable.unlock_descriptor(descriptor)
        os.close(descriptor)


def download(url: str) -> bytes:
    with urlopen(url, timeout=300) as response:
        return response.read()


def run_logged(argv: list[str], environment: dict, log: Path) -> None:
    """Run one install step, appending its output to the install log."""
    with Path(log).open("ab") as output:
        start = output.tell()
        try:
            result = subprocess.run(argv, env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                    timeout=INSTALL_TIMEOUT, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ToolError("tools_install_failed", f"{argv[0]} {argv[1]}: {error}") from error
    if result.returncode:
        with Path(log).open("rb") as source:
            source.seek(start)
            tail = source.read().decode("utf-8", "replace")[-4000:].strip().splitlines()[-5:]
        raise ToolError("tools_install_failed", f"{argv[0]} {argv[1]} exited {result.returncode}: " + "\n".join(tail))


def certificate_arguments(platform: str) -> list[str]:
    """micromamba verifies HTTPS with the system's bundle and aborts without one (minimal Linux images).

    A system bundle, which may carry a company's own CA, is always preferred; otherwise certifi's, when present.
    """
    if platform != "linux" or any(Path(path).exists() for path in SYSTEM_CA_BUNDLES):
        return []
    with contextlib.suppress(ImportError):
        import certifi
        return ["--ssl-verify", certifi.where()]
    return []


def install_software(tools: Path, *, platform: str | None = None, arch: str | None = None, on_step=None,
                     fetch=None, run=None) -> dict:
    """Install or repair the managed environment.

    Download the pinned micromamba and check its SHA-256, create the environment from conda-forge, then drop the
    package cache. Output goes to `install.log` in the tools folder. `fetch` and `run` replace the network and the
    processes in tests.
    """
    tools = Path(tools)
    platform = platform or sys.platform
    arch = arch or architecture()
    target = MICROMAMBA_ASSETS.get(f"{platform}-{arch}")
    if not target:
        raise ToolError("unsupported_platform", f"No managed tools are published for {platform}-{arch}.")
    asset, sha256 = target
    make_directory(tools / "bin")
    steps = []
    def step(name):
        steps.append(name)
        if on_step:
            on_step(name)
    with install_lock(tools):
        log = tools / "install.log"
        log.write_text(f"Agent Factory tools install {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n", encoding="utf-8")
        micromamba = tools / "bin" / ("micromamba.exe" if platform == "win32" else "micromamba")
        current = hashlib.sha256(micromamba.read_bytes()).hexdigest() if micromamba.exists() else None
        if current != sha256:
            step("download")
            binary = (fetch or download)(f"https://github.com/mamba-org/micromamba-releases/releases/download/{MICROMAMBA_RELEASE}/{asset}")
            digest = hashlib.sha256(binary).hexdigest()
            if digest != sha256:
                raise ToolError("tools_checksum_mismatch", f"micromamba checksum mismatch (expected {sha256}, got {digest}).")
            partial = micromamba.with_name(micromamba.name + ".download")
            partial.write_bytes(binary)
            if platform != "win32":
                partial.chmod(0o755)
            portable.replace(partial, micromamba)
        step("environment")
        environment = {**os.environ, "MAMBA_ROOT_PREFIX": str(tools / "mamba")}
        env = tools / "env"
        # A partial environment from an interrupted install is replaced rather than patched.
        if env.exists() and not software_complete(tools, platform):
            shutil.rmtree(env)
        run = run or run_logged
        run([str(micromamba), "install" if env.exists() else "create", "-y", "-p", str(env), *certificate_arguments(platform),
             "--override-channels", "-c", "conda-forge", *MANAGED_PACKAGES], environment, log)
        step("cleanup")
        run([str(micromamba), "clean", "-a", "-y"], environment, log)
        if not software_complete(tools, platform):
            raise ToolError("tools_incomplete", f"The environment was created but some tools are missing; see {log}.")
    return {**status(tools, platform), "steps": steps}


def _extract(archive: Path, temporary: Path, windows: bool) -> None:
    if windows:
        with zipfile.ZipFile(archive) as package:
            if any(not (temporary / item.filename).resolve().is_relative_to(temporary) for item in package.infolist()):
                raise ToolError("download_failed", "Unsafe Node.js archive")
            package.extractall(temporary)
        return
    with tarfile.open(archive) as package:
        for member in package.getmembers():
            if not (temporary / member.name).resolve().is_relative_to(temporary) or member.isdev() or member.isfifo():
                raise ToolError("download_failed", "Unsafe Node.js archive")
            if (member.issym() or member.islnk()) and not (temporary / member.name).parent.joinpath(member.linkname).resolve().is_relative_to(temporary):
                raise ToolError("download_failed", "Unsafe Node.js archive link")
        if hasattr(tarfile, "data_filter"):
            package.extractall(temporary, filter="data")
            return
        # Python 3.10 before the extraction-filter backport. Recheck each path after earlier links have actually been created.
        for member in package.getmembers():
            destination = temporary / member.name
            link = temporary / member.linkname if member.islnk() else destination.parent / member.linkname
            if (not destination.resolve().is_relative_to(temporary)
                    or (member.issym() or member.islnk()) and not link.resolve().is_relative_to(temporary)
                    or not (member.isfile() or member.isdir() or member.issym() or member.islnk())):
                raise ToolError("download_failed", "Unsafe Node.js archive")
            package.extract(member, temporary)


def install_node(tools: Path) -> Path:
    """Download the pinned official Node.js, check it against the published SHA-256 and place it under `testing/node`."""
    testing = make_directory(testing_paths(tools)["testing"])
    system = {"Linux": "linux", "Darwin": "darwin", "Windows": "win"}.get(platform_module.system())
    arch = architecture()
    if not system or not arch:
        raise ToolError("unsupported_platform", "Install Node.js 20+ on this platform and retry")
    stem = f"node-v{NODE_VERSION}-{system}-{arch}"
    filename = stem + (".zip" if system == "win" else ".tar.gz")
    base = f"https://nodejs.org/dist/v{NODE_VERSION}/"
    with tempfile.TemporaryDirectory(prefix="af-test-node-", dir=testing) as temporary:
        temporary = Path(temporary)
        archive = temporary / filename
        with urlopen(base + "SHASUMS256.txt", timeout=60) as response:
            sums = response.read().decode()
        expected = next((line.split()[0] for line in sums.splitlines() if line.split()[-1] == filename), None)
        if not expected:
            raise ToolError("download_failed", "Official Node.js checksum is missing")
        with urlopen(base + filename, timeout=120) as response, archive.open("wb") as output:
            shutil.copyfileobj(response, output)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
            raise ToolError("download_failed", "Node.js SHA256 verification failed")
        _extract(archive, temporary, system == "win")
        destination = testing / "node"
        if destination.exists():
            raise ToolError("node_install_conflict", "Managed Node.js is damaged; select a working Node.js path in Providers")
        (temporary / stem).rename(destination)
    return destination


def _run(argv: list[str], environment: dict, timeout: float) -> None:
    try:
        result = subprocess.run(argv, cwd=Path.home(), env=environment, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ToolError("dependency_failed", str(error)) from error
    if result.returncode:
        raise ToolError("dependency_failed", (result.stderr or result.stdout).strip()[-12000:] or f"{argv[0]} exited {result.returncode}")


def install_playwright(tools: Path, npm: list[str], environment: dict) -> Path:
    """Install the pinned Playwright package into `testing/node_modules`, without its install scripts."""
    testing = make_directory(testing_paths(tools)["testing"])
    _run([*npm, "install", "--prefix", str(testing), "--no-audit", "--no-fund", "--ignore-scripts", f"playwright@{PLAYWRIGHT_VERSION}"], environment, 600)
    return testing_paths(tools)["playwright"]


def install_chromium(node: str, module: str, environment: dict) -> None:
    """Install Playwright's Chromium into the browsers folder the environment names (`PLAYWRIGHT_BROWSERS_PATH`)."""
    _run([node, str(Path(module) / "cli.js"), "install", "chromium"], environment, 600)
