import os
import time
from pathlib import Path

import pytest

from repolens.ingest.walker import (
    FileLimitExceededError,
    IgnoreFileError,
    IgnoreLimits,
    Language,
    SourceFile,
    Walk,
    detect_language,
    walk_repository,
)


def write(root: Path, rel_path: str, content: str | bytes = "x = 1\n") -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def paths(walk: Walk) -> list[str]:
    return [source.path for source in walk.files]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


@pytest.mark.parametrize(
    ("path", "language"),
    [
        ("src/app.ts", Language.TYPESCRIPT),
        ("src/App.tsx", Language.TYPESCRIPT),
        ("lib/index.mts", Language.TYPESCRIPT),
        ("lib/index.js", Language.JAVASCRIPT),
        ("lib/view.jsx", Language.JAVASCRIPT),
        ("lib/config.cjs", Language.JAVASCRIPT),
        ("pkg/main.py", Language.PYTHON),
        ("pkg/stubs.pyi", Language.PYTHON),
        ("README.md", Language.MARKDOWN),
        ("docs/GUIDE.MD", Language.MARKDOWN),
        ("Cargo.toml", None),
        ("Makefile", None),
        ("image.png", None),
    ],
)
def test_detect_language(path: str, language: Language | None) -> None:
    assert detect_language(path) == language


def test_walk_returns_supported_files_sorted_with_text(repo: Path) -> None:
    write(repo, "src/b.ts", "export const b = 2;\n")
    write(repo, "src/a.py", "a = 1\n")
    write(repo, "README.md", "# Title\n")
    write(repo, "package.json", "{}\n")

    assert walk_repository(repo).files == [
        SourceFile("README.md", Language.MARKDOWN, "# Title\n"),
        SourceFile("src/a.py", Language.PYTHON, "a = 1\n"),
        SourceFile("src/b.ts", Language.TYPESCRIPT, "export const b = 2;\n"),
    ]


def test_walk_respects_root_gitignore(repo: Path) -> None:
    write(repo, ".gitignore", "node_modules/\n*.gen.ts\n!keep.gen.ts\n/dist\n")
    write(repo, "node_modules/lib/index.js")
    write(repo, "src/api.gen.ts")
    write(repo, "src/keep.gen.ts")
    write(repo, "dist/bundle.js")
    write(repo, "src/dist/kept.js")
    write(repo, "src/main.ts")

    assert paths(walk_repository(repo)) == ["src/dist/kept.js", "src/keep.gen.ts", "src/main.ts"]


def test_nested_gitignore_applies_below_its_directory_and_overrides_parent(repo: Path) -> None:
    write(repo, ".gitignore", "*.log.md\nfixtures.py\n")
    write(repo, "pkg/.gitignore", "local.py\n!fixtures.py\n")
    write(repo, "pkg/local.py")
    write(repo, "pkg/fixtures.py")
    write(repo, "local.py")
    write(repo, "fixtures.py")
    write(repo, "pkg/run.log.md")

    assert paths(walk_repository(repo)) == ["local.py", "pkg/fixtures.py"]


def test_files_inside_an_ignored_directory_cannot_be_reincluded(repo: Path) -> None:
    write(repo, ".gitignore", "build/\n!build/keep.py\n")
    write(repo, "build/keep.py")

    assert walk_repository(repo).files == []


def test_git_directory_is_never_walked(repo: Path) -> None:
    write(repo, ".git/hooks/post-checkout.py")
    write(repo, "main.py")

    assert paths(walk_repository(repo)) == ["main.py"]


def test_binary_files_are_skipped(repo: Path) -> None:
    write(repo, "data.py", b"header\0\x01\x02payload")
    write(repo, "text.py")

    assert paths(walk_repository(repo)) == ["text.py"]


def test_non_utf8_files_are_skipped(repo: Path) -> None:
    write(repo, "latin1.py", "name = 'caf\xe9'\n".encode("latin-1"))

    assert walk_repository(repo).files == []


def test_utf8_bom_is_dropped(repo: Path) -> None:
    write(repo, "bom.py", b"\xef\xbb\xbfx = 1\n")

    assert walk_repository(repo).files[0].text == "x = 1\n"


def test_files_over_the_size_limit_are_skipped(repo: Path) -> None:
    write(repo, "at_limit.py", b"#" * 100)
    write(repo, "over_limit.py", b"#" * 101)

    assert paths(walk_repository(repo, max_file_bytes=100)) == ["at_limit.py"]


def test_default_size_limit_is_one_mebibyte(repo: Path) -> None:
    write(repo, "big.md", b"a" * (1024 * 1024 + 1))
    write(repo, "ok.md", b"a" * (1024 * 1024))

    assert paths(walk_repository(repo)) == ["ok.md"]


def test_file_count_limit_is_enforced(repo: Path) -> None:
    for index in range(3):
        write(repo, f"m{index}.py")
    write(repo, "notes.txt")

    assert len(walk_repository(repo, max_files=3).files) == 3
    with pytest.raises(FileLimitExceededError):
        walk_repository(repo, max_files=2)


def test_symlinks_are_never_followed(tmp_path: Path, repo: Path) -> None:
    outside = tmp_path / "outside"
    write(outside, "secret.py", "TOKEN = 'leak'\n")
    write(repo, "real/inside.py")
    (repo / "secret.py").symlink_to(outside / "secret.py")
    (repo / "linked_dir").symlink_to(outside, target_is_directory=True)
    (repo / "alias.py").symlink_to(repo / "real" / "inside.py")
    (repo / "loop").symlink_to(repo, target_is_directory=True)

    assert paths(walk_repository(repo)) == ["real/inside.py"]


def test_symlinked_gitignore_is_not_read(tmp_path: Path, repo: Path) -> None:
    write(tmp_path, "outside.gitignore", "*.py\n")
    (repo / ".gitignore").symlink_to(tmp_path / "outside.gitignore")
    write(repo, "main.py")

    assert paths(walk_repository(repo)) == ["main.py"]


def test_special_files_are_skipped(repo: Path) -> None:
    os.mkfifo(repo / "pipe.py")
    write(repo, "main.py")

    assert paths(walk_repository(repo)) == ["main.py"]


def test_root_must_be_an_existing_directory(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        walk_repository(tmp_path / "missing")
    with pytest.raises(NotADirectoryError):
        walk_repository(write(tmp_path, "file.py"))


def test_an_ignore_file_over_the_size_limit_fails_the_walk(repo: Path) -> None:
    write(repo, "pkg/.gitignore", "*.log\n" * 20)
    write(repo, "pkg/main.py")
    limits = IgnoreLimits(max_bytes=20 * len("*.log\n"))

    assert paths(walk_repository(repo, ignore_limits=limits)) == ["pkg/main.py"]
    with pytest.raises(IgnoreFileError, match=r"^pkg/\.gitignore is larger than 119 bytes$"):
        walk_repository(repo, ignore_limits=IgnoreLimits(max_bytes=119))


def test_pattern_count_and_length_limits(repo: Path) -> None:
    # Comments, blank lines and invalid lines are no patterns, so they do not count.
    write(repo, ".gitignore", "# build output\n\n!\na.py\nb.py\nc.py\n")
    write(repo, "main.py")
    limits = IgnoreLimits(max_patterns=3, max_pattern_chars=len("# build output"))

    assert paths(walk_repository(repo, ignore_limits=limits)) == ["main.py"]
    with pytest.raises(IgnoreFileError, match=r"^\.gitignore has more than 2 patterns$"):
        walk_repository(repo, ignore_limits=IgnoreLimits(max_patterns=2))
    with pytest.raises(IgnoreFileError, match=r"^\.gitignore line 1 is longer than 13 characters$"):
        walk_repository(repo, ignore_limits=IgnoreLimits(max_pattern_chars=13))


def test_default_ignore_limits_fit_large_real_ignore_files(repo: Path) -> None:
    # The largest github/gitignore templates (VisualStudio, Python) have about 400 lines.
    write(repo, ".gitignore", "".join(f"**/build{index}/\n" for index in range(900)))
    write(repo, "build1/x.py")
    write(repo, "main.py")

    assert paths(walk_repository(repo)) == ["main.py"]


def test_patterns_too_complex_to_match_fail_with_a_clear_error(repo: Path) -> None:
    write(repo, ".gitignore", "".join("*a" * 16 + f"x{index}\n" for index in range(500)))
    write(repo, "main.py")

    with pytest.raises(IgnoreFileError, match=r"^\.gitignore has patterns too complex to match$"):
        walk_repository(repo)


def test_invalid_ignore_lines_are_skipped_as_git_skips_them(repo: Path) -> None:
    write(repo, ".gitignore", "!\nbuild\\\n\\/\n*.gen.py\n")
    write(repo, "api.gen.py")
    write(repo, "build/main.py")

    assert paths(walk_repository(repo)) == ["build/main.py"]


def test_many_wildcards_against_a_long_name_match_in_linear_time(repo: Path) -> None:
    # A backtracking matcher takes minutes here; 8 wildcards on 60 characters already take 20 s.
    write(repo, ".gitignore", "*a" * 16 + "b\n" + "**/a**a**a**a**b\n")
    deep = "/".join(["a" * 200] * 8)
    write(repo, f"{deep}/main.py")

    started = time.perf_counter()
    found = walk_repository(repo)
    elapsed = time.perf_counter() - started

    assert paths(found) == [f"{deep}/main.py"]
    assert elapsed < 1


@pytest.mark.parametrize(
    "name",
    [
        "bell\x07.py",  # control
        "new\nline.py",  # control
        "zero\u200bwidth.py",  # zero-width space
        "evil\u202eyp.md",  # right-to-left override
        "isolate\u2066.ts",  # left-to-right isolate
        "line\u2028sep.py",  # line separator
        "para\u2029sep.py",  # paragraph separator
        os.fsdecode(b"latin\xe9.py"),  # not UTF-8
    ],
)
def test_files_with_unusable_names_are_skipped_and_counted(repo: Path, name: str) -> None:
    # A .gitignore makes the walker match paths with RE2, which cannot take a name that is not
    # UTF-8, so the name is checked first.
    write(repo, ".gitignore", "*.log\n")
    write(repo, "ok.py")
    write(repo, name)

    walk = walk_repository(repo)

    assert (paths(walk), walk.skipped_paths) == (["ok.py"], 1)


def test_a_directory_with_an_unusable_name_is_skipped_as_one_path(repo: Path) -> None:
    write(repo, ".gitignore", "*.log\n")
    write(repo, "hidden\u200b/a.py")
    write(repo, "hidden\u200b/b.py")
    write(repo, "src/main.py")

    walk = walk_repository(repo)

    assert (paths(walk), walk.skipped_paths) == (["src/main.py"], 1)


def test_unusable_names_of_files_that_would_not_be_indexed_are_not_counted(repo: Path) -> None:
    write(repo, "image\u200b.png", b"\x89PNG")
    write(repo, "main.py")

    assert walk_repository(repo).skipped_paths == 0


def test_readable_unicode_names_are_kept(repo: Path) -> None:
    write(repo, "docs/Überblick_概要.md", "# Hi\n")

    walk = walk_repository(repo)

    assert (paths(walk), walk.skipped_paths) == (["docs/Überblick_概要.md"], 0)


def test_a_nul_byte_anywhere_marks_a_file_as_binary(repo: Path) -> None:
    write(repo, "late.py", b"x = 1\n" * 2000 + b"\0")
    write(repo, "main.py")

    assert paths(walk_repository(repo)) == ["main.py"]
