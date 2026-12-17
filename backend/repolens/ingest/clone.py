"""Validate GitHub URLs and shallow-clone repositories without running any of their code.

Git runs with no system or user config, no inherited ``GIT_*`` or ``SSH_ASKPASS`` variables, no
askpass or credential helpers, no hook templates and only the source's protocol enabled, so
neither the repository nor this machine's git setup can add hooks, filters or other commands to
a clone, and git never asks for credentials.

The clone is fetched without a work tree first, and its tree's total blob size and entry count
are checked before any file is written. A poll of the checkout's size stays as a backstop. File
system work (the poll and removing the clone) runs in a thread, off the event loop.
"""

import asyncio
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

MAX_CLONE_BYTES = 200 * 1024 * 1024
MAX_CLONE_ENTRIES = 100_000
CLONE_TIMEOUT_SECONDS = 300.0
_POLL_SECONDS = 0.2

_GITHUB_URL = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})"
    r"/(?P<name>[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?"
)
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}")
# GitHub clones use https; local file sources exist for tests. Never ext:: or ssh.
_SCHEMES = frozenset({"https", "file"})


class InvalidRepositoryError(ValueError):
    """The URL or ref is not one RepoLens accepts."""


class CloneError(Exception):
    """git could not clone the repository."""


class CloneTooLargeError(CloneError):
    """The repository is over the size or entry limit, so it was not checked out or was stopped."""


@dataclass(frozen=True, slots=True)
class GitHubRepository:
    owner: str
    name: str

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.name}"


@dataclass(frozen=True, slots=True)
class Checkout:
    root: Path
    commit_sha: str


def parse_github_url(url: str) -> GitHubRepository:
    """Accept only ``https://github.com/<owner>/<repo>``, with an optional ``.git`` or ``/``."""
    match = _GITHUB_URL.fullmatch(url.strip())
    if match is None or match["name"] in {".", ".."}:
        raise InvalidRepositoryError("only https://github.com/<owner>/<repo> URLs are accepted")
    return GitHubRepository(owner=match["owner"], name=match["name"])


def validate_ref(ref: str) -> None:
    """Accept branch and tag names only: nothing git could read as an option or a range."""
    if _REF.fullmatch(ref) is None or ".." in ref:
        raise InvalidRepositoryError(f"invalid ref: {ref!r}")


def clone_github(
    repository: GitHubRepository,
    ref: str | None,
    *,
    max_bytes: int = MAX_CLONE_BYTES,
    max_entries: int = MAX_CLONE_ENTRIES,
) -> AbstractAsyncContextManager[Checkout]:
    return shallow_clone(repository.url, ref=ref, max_bytes=max_bytes, max_entries=max_entries)


@asynccontextmanager
async def shallow_clone(
    source: str,
    *,
    ref: str | None = None,
    max_bytes: int = MAX_CLONE_BYTES,
    max_entries: int = MAX_CLONE_ENTRIES,
    timeout: float = CLONE_TIMEOUT_SECONDS,
) -> AsyncIterator[Checkout]:
    """Clone ``source`` at ``ref`` (a branch or tag; default branch if None) into a temporary
    directory that is removed when the context exits, whether or not the body succeeded.

    Raises ``CloneTooLargeError`` when the tree holds more than ``max_bytes`` of file content or
    more than ``max_entries`` entries.
    """
    if urlsplit(source).scheme not in _SCHEMES:
        raise InvalidRepositoryError("only https and file sources can be cloned")
    if ref is not None:
        validate_ref(ref)
    scratch = Path(tempfile.mkdtemp(prefix="repolens-clone-"))
    try:
        root = scratch / "repo"
        deadline = asyncio.get_running_loop().time() + timeout
        limits = _Limits(max_bytes=max_bytes, max_entries=max_entries, deadline=deadline)
        await _clone(source, root, ref=ref, limits=limits)
        await _check_tree(root, limits)
        await _checkout(root, limits)
        commit_sha = await _head_commit(root)
        yield Checkout(root=root, commit_sha=commit_sha)
    finally:
        await asyncio.to_thread(shutil.rmtree, scratch, ignore_errors=True)


@dataclass(frozen=True, slots=True)
class _Limits:
    max_bytes: int
    max_entries: int
    deadline: float
    """Event-loop time by which the whole clone must be done."""

    def too_large(self) -> CloneTooLargeError:
        return CloneTooLargeError(
            f"repository is larger than {self.max_bytes} bytes or {self.max_entries} entries"
        )


async def _clone(source: str, root: Path, *, ref: str | None, limits: _Limits) -> None:
    scheme = urlsplit(source).scheme
    branch = ["--branch", ref] if ref is not None else []
    await _run_watched(
        "clone",
        [
            "-c",
            f"protocol.{scheme}.allow=always",
            "clone",
            "--depth=1",
            "--single-branch",
            "--no-tags",
            "--no-checkout",
            "--template=",
            *branch,
            "--",
            source,
            str(root),
        ],
        root,
        limits,
        work_tree_only=False,
    )


async def _check_tree(root: Path, limits: _Limits) -> None:
    """Sum the blob sizes and count the entries of HEAD's tree, before anything is written."""
    listing = await _git_output(root, "ls-tree", "-r", "-l", "-z", "HEAD")
    total = 0
    entries = 0
    for record in listing.split(b"\0"):
        if not record:
            continue
        entries += 1
        size = record.split(b"\t", 1)[0].split()[3]
        if size != b"-":  # a submodule has no size
            total += int(size)
    if total > limits.max_bytes or entries > limits.max_entries:
        raise limits.too_large()


async def _checkout(root: Path, limits: _Limits) -> None:
    """Write HEAD's tree into the empty work tree; nothing there can be overwritten."""
    await _run_watched(
        "checkout",
        ["-C", str(root), "read-tree", "--reset", "-u", "HEAD"],
        root,
        limits,
        work_tree_only=True,
    )


async def _run_watched(
    step: str, args: list[str], root: Path, limits: _Limits, *, work_tree_only: bool
) -> None:
    """Run git, stopping it when ``root`` grows past the limits or the deadline passes.

    While cloning only ``.git`` exists, so the downloaded bytes are measured; during checkout
    only the work tree is, so the poll counts the files and bytes the tree check counted.
    """
    process = await asyncio.create_subprocess_exec(
        *_git_command(args),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=_git_env(),
    )
    assert process.stderr is not None
    stderr = asyncio.create_task(process.stderr.read())
    loop = asyncio.get_running_loop()
    try:
        while True:
            try:
                await asyncio.wait_for(process.wait(), _POLL_SECONDS)
                break
            except TimeoutError:
                pass
            if await asyncio.to_thread(_over_limits, root, limits, work_tree_only):
                raise limits.too_large()
            if loop.time() > limits.deadline:
                raise CloneError(f"clone took longer than the time limit ({step})")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        message = (await stderr).decode("utf-8", errors="replace").strip()

    if process.returncode != 0:
        detail = message.splitlines()[-1] if message else f"exit code {process.returncode}"
        raise CloneError(f"git {step} failed: {detail}")
    if await asyncio.to_thread(_over_limits, root, limits, work_tree_only):
        raise limits.too_large()


async def _head_commit(root: Path) -> str:
    output = await _git_output(root, "rev-parse", "HEAD")
    return output.decode().strip()


async def _git_output(root: Path, *args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *_git_command(["-C", str(root), *args]),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=_git_env(),
    )
    output, _ = await process.communicate()
    if process.returncode != 0:
        raise CloneError(f"could not read the clone (git {args[0]})")
    return output


def _git_command(args: list[str]) -> list[str]:
    """git with every protocol off unless ``args`` enables one, and no hooks, askpass,
    credential helper or file system monitor."""
    return [
        "git",
        "-c",
        "protocol.allow=never",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.askPass=",
        "-c",
        "credential.helper=",
        "-c",
        "core.fsmonitor=false",
        *args,
    ]


def _git_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and key != "SSH_ASKPASS"
    }
    return env | {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


def _over_limits(root: Path, limits: _Limits, work_tree_only: bool) -> bool:
    """Whether the files under ``root`` exceed the limits.

    With ``work_tree_only`` it counts the checkout's files and bytes and skips ``.git``; without
    it, while only ``.git`` exists, it counts the downloaded bytes alone, since the number of
    files git keeps there says nothing about the repository.
    """
    total = 0
    entries = 0
    for directory, directories, files in os.walk(root):
        if work_tree_only and directory == str(root) and ".git" in directories:
            directories.remove(".git")
        entries += len(files)
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except FileNotFoundError:
                continue  # git removes temporary files while it runs
        if total > limits.max_bytes or (work_tree_only and entries > limits.max_entries):
            return True
    return False
