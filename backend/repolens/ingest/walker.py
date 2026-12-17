"""Walk a checked-out repository and collect the source files worth indexing.

The walker reads files only. It never runs git or anything else from the repository, never
follows symlinks, and opens nothing but regular files below the root.

A repository's ``.gitignore`` files are untrusted input too: each one is bounded in size, pattern
count and pattern length, and patterns are matched with RE2, which runs in linear time instead of
backtracking.

Paths are cited in answers and written into chunk headers, so a file or directory whose name is
not valid UTF-8 or holds control, zero-width, bidirectional or line-separator characters is
skipped and counted, never indexed; one such name never fails the walk.
"""

import os
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

import re2
from pathspec import GitIgnoreSpec
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

MAX_FILE_BYTES = 1024 * 1024
MAX_FILES = 5000
# Control (Cc), format such as zero-width and bidirectional marks (Cf), surrogates left by a
# name that is not UTF-8 (Cs), and line and paragraph separators (Zl, Zp).
_UNUSABLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
MAX_IGNORE_BYTES = 64 * 1024
MAX_IGNORE_PATTERNS = 1000
MAX_IGNORE_PATTERN_CHARS = 1024


class Language(StrEnum):
    TYPESCRIPT = "typescript"
    JAVASCRIPT = "javascript"
    PYTHON = "python"
    MARKDOWN = "markdown"


_LANGUAGE_BY_SUFFIX = {
    ".ts": Language.TYPESCRIPT,
    ".tsx": Language.TYPESCRIPT,
    ".mts": Language.TYPESCRIPT,
    ".cts": Language.TYPESCRIPT,
    ".js": Language.JAVASCRIPT,
    ".jsx": Language.JAVASCRIPT,
    ".mjs": Language.JAVASCRIPT,
    ".cjs": Language.JAVASCRIPT,
    ".py": Language.PYTHON,
    ".pyi": Language.PYTHON,
    ".md": Language.MARKDOWN,
    ".markdown": Language.MARKDOWN,
}


@dataclass(frozen=True, slots=True)
class SourceFile:
    path: str
    """POSIX path relative to the repository root, as cited in answers."""
    language: Language
    text: str


class FileLimitExceededError(Exception):
    """The repository holds more indexable files than the walker accepts."""


class IgnoreFileError(Exception):
    """A ``.gitignore`` file is over a limit, or its patterns are too complex to match."""


@dataclass(frozen=True, slots=True)
class IgnoreLimits:
    max_bytes: int = MAX_IGNORE_BYTES
    max_patterns: int = MAX_IGNORE_PATTERNS
    max_pattern_chars: int = MAX_IGNORE_PATTERN_CHARS


def detect_language(path: str) -> Language | None:
    return _LANGUAGE_BY_SUFFIX.get(PurePosixPath(path).suffix.lower())


@dataclass(frozen=True, slots=True)
class Walk:
    files: list[SourceFile]
    """The indexable files, sorted by path."""
    skipped_paths: int
    """Indexable files and directories skipped because their name is unusable as a path."""


def usable_name(name: str) -> bool:
    """Whether a file or directory name is valid UTF-8 without control or invisible characters."""
    return not any(unicodedata.category(char) in _UNUSABLE_CATEGORIES for char in name)


@dataclass(frozen=True, slots=True)
class _IgnoreRules:
    base: PurePosixPath
    spec: GitIgnoreSpec


def walk_repository(
    root: Path,
    *,
    max_files: int = MAX_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
    ignore_limits: IgnoreLimits = IgnoreLimits(),
) -> Walk:
    """Return the indexable files below ``root``, sorted by path, and how many were skipped.

    Raises ``FileLimitExceededError`` when more than ``max_files`` files qualify, rather than
    indexing an arbitrary subset, and ``IgnoreFileError`` for a ``.gitignore`` over
    ``ignore_limits``.
    """
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)

    files: list[SourceFile] = []
    skipped = 0
    pending = [PurePosixPath()]
    rules_by_dir: dict[PurePosixPath, tuple[_IgnoreRules, ...]] = {PurePosixPath(): ()}

    while pending:
        rel_dir = pending.pop()
        abs_dir = root / rel_dir
        rules = rules_by_dir.pop(rel_dir)
        own_rules = _read_ignore_rules(abs_dir, rel_dir, ignore_limits)
        if own_rules is not None:
            rules = (*rules, own_rules)

        with os.scandir(abs_dir) as entries:
            for entry in entries:
                rel_path = rel_dir / entry.name
                if entry.is_symlink():
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                if not usable_name(entry.name):
                    # Checked before the ignore rules, which RE2 cannot match on such a name.
                    if is_dir or detect_language(entry.name) is not None:
                        skipped += 1
                    continue
                if is_dir:
                    if entry.name != ".git" and not _is_ignored(rules, rel_path, is_dir=True):
                        pending.append(rel_path)
                        rules_by_dir[rel_path] = rules
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                language = detect_language(entry.name)
                if language is None or _is_ignored(rules, rel_path, is_dir=False):
                    continue
                text = _read_text(Path(entry.path), max_file_bytes)
                if text is None:
                    continue
                if len(files) == max_files:
                    raise FileLimitExceededError(
                        f"repository has more than {max_files} indexable files"
                    )
                files.append(SourceFile(path=rel_path.as_posix(), language=language, text=text))

    return Walk(files=sorted(files, key=lambda source: source.path), skipped_paths=skipped)


def _read_ignore_rules(
    abs_dir: Path, rel_dir: PurePosixPath, limits: IgnoreLimits
) -> _IgnoreRules | None:
    gitignore = abs_dir / ".gitignore"
    if gitignore.is_symlink() or not gitignore.is_file():
        return None
    name = (rel_dir / ".gitignore").as_posix()
    with gitignore.open("rb") as handle:
        data = handle.read(limits.max_bytes + 1)
    if len(data) > limits.max_bytes:
        raise IgnoreFileError(f"{name} is larger than {limits.max_bytes} bytes")

    patterns: list[GitIgnoreSpecPattern] = []
    for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), start=1):
        if len(line) > limits.max_pattern_chars:
            raise IgnoreFileError(
                f"{name} line {number} is longer than {limits.max_pattern_chars} characters"
            )
        if not line:
            continue
        try:
            pattern = GitIgnoreSpecPattern(line)
        except ValueError:
            continue  # git ignores a line that is not a valid pattern, such as a lone "!"
        if pattern.include is None:
            continue  # a comment or blank line
        patterns.append(pattern)
        if len(patterns) > limits.max_patterns:
            raise IgnoreFileError(f"{name} has more than {limits.max_patterns} patterns")
    try:
        spec = GitIgnoreSpec(patterns, backend="re2")
    except re2.error as exc:
        raise IgnoreFileError(f"{name} has patterns too complex to match") from exc
    return _IgnoreRules(base=rel_dir, spec=spec)


def _is_ignored(rules: tuple[_IgnoreRules, ...], rel_path: PurePosixPath, *, is_dir: bool) -> bool:
    # Deeper .gitignore files take precedence, so the last rule set with an opinion wins.
    for rule in reversed(rules):
        candidate = rel_path.relative_to(rule.base).as_posix() + ("/" if is_dir else "")
        include = rule.spec.check_file(candidate).include
        if include is not None:
            return include
    return False


def _read_text(path: Path, max_file_bytes: int) -> str | None:
    """Return the file as text, or None when it is too large, binary or not UTF-8."""
    with path.open("rb") as handle:
        data = handle.read(max_file_bytes + 1)
    if len(data) > max_file_bytes or b"\0" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
