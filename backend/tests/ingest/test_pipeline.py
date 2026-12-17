import asyncio
import os
import tempfile
import time
import uuid
from array import array
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

import httpx2
import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from repolens.db.models import Chunk as ChunkRow
from repolens.db.models import Repo, RepoStatus
from repolens.ingest.chunk import Chunk, Strategy
from repolens.ingest.clone import (
    Checkout,
    GitHubRepository,
    InvalidRepositoryError,
    shallow_clone,
)
from repolens.ingest.pipeline import (
    INTERNAL_ERROR_MESSAGE,
    INTERRUPTED_MESSAGE,
    MAX_CHUNKS,
    MAX_EMBEDDED_TOKENS,
    BudgetExceededError,
    Clone,
    IngestLimits,
    IngestResult,
    WorkerTimeoutError,
    fail_interrupted_jobs,
    index_repository,
    register_repository,
    repository_status,
)
from repolens.ingest.walker import (
    FileLimitExceededError,
    IgnoreFileError,
    IgnoreLimits,
    SourceFile,
)
from repolens.main import create_app
from repolens.providers.embeddings import Embedder, EmbeddingProviderError, FakeEmbedder
from tests.ingest.git_fixtures import make_repo

pytestmark = pytest.mark.anyio

URL = "https://github.com/acme/app"
FILES = {
    "README.md": "# App\n\n## Install\n\nRun it.\n",
    "src/main.py": "def main():\n    return 1\n",
}
LIMITS = IngestLimits(worker_timeout=30.0)


# Chunkers for the worker process, which imports them from this module.
def slow_chunker(_: list[SourceFile]) -> list[Chunk]:
    # Summing a range runs in C and holds the GIL throughout, as a slow regex match does, so a
    # thread would stall the API too.
    sum(range(10**15))
    return []


def crashing_chunker(_: list[SourceFile]) -> list[Chunk]:
    os._exit(3)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def sessions(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine)


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Route temporary directories here so tests can check that clones are removed."""
    directory = tmp_path / "scratch"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def local_clone(
    root: Path, commit_sha: str
) -> tuple[Clone, list[tuple[GitHubRepository, str | None]]]:
    """A clone that serves a local directory and records what was requested."""
    requested: list[tuple[GitHubRepository, str | None]] = []

    @asynccontextmanager
    async def clone(repository: GitHubRepository, ref: str | None) -> AsyncIterator[Checkout]:
        requested.append((repository, ref))
        yield Checkout(root=root, commit_sha=commit_sha)

    return clone, requested


def git_clone_of(source: str) -> Clone:
    def clone(_: GitHubRepository, ref: str | None) -> AbstractAsyncContextManager[Checkout]:
        return shallow_clone(source, ref=ref)

    return clone


def write_tree(root: Path, files: dict[str, str]) -> Path:
    for rel_path, content in files.items():
        (root / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (root / rel_path).write_text(content)
    return root


async def ingest(
    sessions: sessionmaker[Session],
    clone: Clone,
    embedder: Embedder | None = None,
    *,
    url: str = URL,
    ref: str | None = None,
    max_files: int = 100,
) -> IngestResult:
    repo_id = register_repository(sessions, url, ref)
    return await index_repository(
        repo_id,
        embedder=embedder or FakeEmbedder(),
        session_factory=sessions,
        limits=LIMITS,
        clone=clone,
        max_files=max_files,
    )


def count(sessions: sessionmaker[Session], model: type[Repo] | type[ChunkRow]) -> int:
    with sessions() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


class FailingEmbedder(FakeEmbedder):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        raise self._error


def test_registration_records_a_running_repository(sessions: sessionmaker[Session]) -> None:
    repo_id = register_repository(sessions, "https://github.com/acme/app.git/", "v1.2")

    with sessions() as session:
        repo = session.get_one(Repo, repo_id)
        assert (repo.url, repo.ref, repo.commit_sha) == (URL, "v1.2", None)
        assert (repo.status, repo.error) == (RepoStatus.RUNNING, None)


@pytest.mark.parametrize(
    ("url", "ref"),
    [
        ("https://gitlab.com/acme/app", None),
        ("file:///etc", None),
        ("acme/app", None),
        (URL, "--upload-pack=touch"),
        (URL, "main..dev"),
    ],
)
def test_rejected_requests_store_nothing(
    sessions: sessionmaker[Session], url: str, ref: str | None
) -> None:
    with pytest.raises(InvalidRepositoryError):
        register_repository(sessions, url, ref)

    assert count(sessions, Repo) == 0


async def test_indexing_stores_every_strategy_and_marks_done(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, requested = local_clone(write_tree(tmp_path, FILES), "abc123")

    result = await ingest(sessions, clone, ref="main")

    assert requested == [(GitHubRepository("acme", "app"), "main")]
    assert (result.url, result.commit_sha) == (URL, "abc123")
    assert result.chunk_counts == {Strategy.NAIVE: 2, Strategy.AST: 3, Strategy.MARKDOWN: 2}
    with sessions() as session:
        repo = session.get_one(Repo, result.repo_id)
        assert (repo.status, repo.commit_sha, repo.error) == (RepoStatus.DONE, "abc123", None)
        rows = session.scalars(
            select(ChunkRow).order_by(ChunkRow.strategy, ChunkRow.path, ChunkRow.start_line)
        )
        stored = [
            (row.strategy, row.path, row.start_line, row.end_line, row.kind, row.symbol)
            for row in rows
        ]
        # AST chunks sit beside the naive ones; for documentation they are the heading sections.
        assert stored == [
            ("ast", "README.md", 1, 2, "section", None),
            ("ast", "README.md", 3, 5, "section", None),
            ("ast", "src/main.py", 1, 2, "function", "main"),
            ("markdown", "README.md", 1, 2, "section", None),
            ("markdown", "README.md", 3, 5, "section", None),
            ("naive", "README.md", 1, 5, "window", None),
            ("naive", "src/main.py", 1, 2, "window", None),
        ]
        assert session.scalar(select(func.count()).where(ChunkRow.embedding.is_(None))) == 0
        assert set(session.scalars(select(ChunkRow.embedding_model))) == {"fake"}


async def test_status_reports_chunk_counts_per_strategy(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    result = await ingest(sessions, clone)

    found = repository_status(sessions, result.repo_id)

    assert found is not None
    assert (found.status, found.commit_sha) == (RepoStatus.DONE, "abc123")
    assert found.chunk_counts == {Strategy.NAIVE: 2, Strategy.AST: 3, Strategy.MARKDOWN: 2}
    assert repository_status(sessions, uuid.uuid4()) is None


async def test_identical_contents_are_embedded_once(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, {"a.py": "same = 1\n", "b.py": "same = 1\n"}), "c1")
    embedder = FakeEmbedder()

    result = await ingest(sessions, clone, embedder)

    # The naive windows match; AST chunks differ because their header names the path.
    assert embedder.calls == [
        [
            "same = 1\n",
            "# path: a.py\n# symbol: module-level code\nsame = 1\n",
            "# path: b.py\n# symbol: module-level code\nsame = 1\n",
        ]
    ]
    assert (result.embedded, result.reused) == (3, 0)


async def test_stored_hashes_are_not_re_embedded(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    root = write_tree(tmp_path, FILES)
    await ingest(sessions, local_clone(root, "abc123")[0])

    (root / "src" / "main.py").write_text("def main():\n    return 2\n")
    embedder = FakeEmbedder()
    result = await ingest(sessions, local_clone(root, "def456")[0], embedder)

    assert embedder.calls == [
        [
            "def main():\n    return 2\n",
            "# path: src/main.py\n# symbol: main (function)\ndef main():\n    return 2\n",
        ]
    ]
    # The README's AST sections share their hashes with its Markdown sections.
    assert (result.embedded, result.reused) == (2, 3)
    assert count(sessions, Repo) == 2


async def test_embeddings_of_another_model_are_not_reused(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    await ingest(sessions, clone, FakeEmbedder(model="old"))

    result = await ingest(sessions, clone, FakeEmbedder(model="new"))

    assert (result.embedded, result.reused) == (5, 0)
    with sessions() as session:
        assert set(session.scalars(select(ChunkRow.embedding_model))) == {"new"}


async def test_reindexing_a_commit_replaces_the_earlier_index(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    first = await ingest(sessions, clone)

    again = await ingest(sessions, clone)

    assert (again.embedded, again.reused) == (0, 5)
    assert repository_status(sessions, first.repo_id) is None
    assert count(sessions, Repo) == 1
    assert count(sessions, ChunkRow) == 7


async def test_walk_failure_marks_failed_removes_the_clone_and_stores_no_chunks(
    tmp_path: Path, sessions: sessionmaker[Session], scratch: Path
) -> None:
    source = make_repo(tmp_path / "origin", FILES)
    repo_id = register_repository(sessions, URL, None)

    with pytest.raises(FileLimitExceededError):
        await index_repository(
            repo_id,
            embedder=FakeEmbedder(),
            session_factory=sessions,
            limits=LIMITS,
            clone=git_clone_of(source),
            max_files=1,
        )

    assert list(scratch.iterdir()) == []
    found = repository_status(sessions, repo_id)
    assert found is not None
    assert found.status is RepoStatus.FAILED
    assert found.error == "repository has more than 1 indexable files"
    assert count(sessions, ChunkRow) == 0


async def test_provider_failure_is_reported_and_stores_no_chunks(
    tmp_path: Path, sessions: sessionmaker[Session], scratch: Path
) -> None:
    source = make_repo(tmp_path / "origin", FILES)
    error = EmbeddingProviderError("Voyage returned HTTP 503: busy", status=503)

    with pytest.raises(EmbeddingProviderError):
        await ingest(sessions, git_clone_of(source), FailingEmbedder(error))

    assert list(scratch.iterdir()) == []
    with sessions() as session:
        repo = session.scalars(select(Repo)).one()
        assert (repo.status, repo.error) == (RepoStatus.FAILED, "Voyage returned HTTP 503: busy")
    assert count(sessions, ChunkRow) == 0


async def test_unexpected_errors_are_reported_generically(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    error = RuntimeError("password=hunter2 leaked in an internal message")

    with pytest.raises(RuntimeError):
        await ingest(sessions, clone, FailingEmbedder(error))

    with sessions() as session:
        assert session.scalars(select(Repo.error)).one() == INTERNAL_ERROR_MESSAGE


async def test_embedder_dimension_must_match_the_column(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, requested = local_clone(tmp_path, "abc123")

    with pytest.raises(ValueError, match="dimension 8"):
        await ingest(sessions, clone, FakeEmbedder(dimension=8))

    assert requested == []
    with sessions() as session:
        assert session.scalars(select(Repo.status)).one() == RepoStatus.FAILED


def test_interrupted_jobs_are_marked_failed(sessions: sessionmaker[Session]) -> None:
    running = register_repository(sessions, URL, None)

    assert fail_interrupted_jobs(sessions) == 1
    assert fail_interrupted_jobs(sessions) == 0
    found = repository_status(sessions, running)
    assert found is not None
    assert (found.status, found.error) == (RepoStatus.FAILED, INTERRUPTED_MESSAGE)


async def test_a_chunking_timeout_fails_the_job_while_the_api_still_answers(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    repo_id = register_repository(sessions, URL, None)
    job = asyncio.create_task(
        index_repository(
            repo_id,
            embedder=FakeEmbedder(),
            session_factory=sessions,
            limits=IngestLimits(worker_timeout=3),
            clone=clone,
            chunker=slow_chunker,
        )
    )
    await asyncio.sleep(1)  # the worker is busy chunking by now

    transport = httpx2.ASGITransport(app=create_app())
    async with httpx2.AsyncClient(transport=transport, base_url="http://localhost") as client:
        started = time.perf_counter()
        response = await client.get("/api/health")
        answered = time.perf_counter() - started

    assert response.status_code == 200
    assert answered < 0.5
    assert not job.done()
    with pytest.raises(WorkerTimeoutError):
        await job
    found = repository_status(sessions, repo_id)
    assert found is not None
    assert (found.status, found.error) == (RepoStatus.FAILED, "chunking took longer than 3 seconds")
    assert count(sessions, ChunkRow) == 0


async def test_a_crashed_chunking_worker_is_reported_generically(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    repo_id = register_repository(sessions, URL, None)

    with pytest.raises(RuntimeError, match="exited with code 3"):
        await index_repository(
            repo_id,
            embedder=FakeEmbedder(),
            session_factory=sessions,
            limits=LIMITS,
            clone=clone,
            chunker=crashing_chunker,
        )

    found = repository_status(sessions, repo_id)
    assert found is not None
    assert (found.status, found.error) == (RepoStatus.FAILED, INTERNAL_ERROR_MESSAGE)


async def test_an_ignore_file_over_a_limit_fails_the_job_with_its_message(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    files = {**FILES, "src/.gitignore": "*.log\n*.tmp\n"}
    clone, _ = local_clone(write_tree(tmp_path, files), "abc123")
    repo_id = register_repository(sessions, URL, None)

    with pytest.raises(IgnoreFileError):
        await index_repository(
            repo_id,
            embedder=FakeEmbedder(),
            session_factory=sessions,
            limits=IngestLimits(worker_timeout=30.0, ignore=IgnoreLimits(max_patterns=1)),
            clone=clone,
        )

    found = repository_status(sessions, repo_id)
    assert found is not None
    assert (found.status, found.error) == (
        RepoStatus.FAILED,
        "src/.gitignore has more than 1 patterns",
    )
    assert count(sessions, ChunkRow) == 0


async def test_walking_the_files_is_time_limited_too(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    # Starting the worker alone takes longer than this limit.
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    repo_id = register_repository(sessions, URL, None)

    with pytest.raises(WorkerTimeoutError):
        await index_repository(
            repo_id,
            embedder=FakeEmbedder(),
            session_factory=sessions,
            limits=IngestLimits(worker_timeout=0.01),
            clone=clone,
        )

    found = repository_status(sessions, repo_id)
    assert found is not None
    assert found.error == "walking files took longer than 0.01 seconds"


async def test_a_job_over_the_chunk_budget_fails_before_embedding(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    repo_id = register_repository(sessions, URL, None)
    embedder = FakeEmbedder()

    with pytest.raises(BudgetExceededError):
        await index_repository(
            repo_id,
            embedder=embedder,
            session_factory=sessions,
            limits=IngestLimits(worker_timeout=30.0, max_chunks=6),
            clone=clone,
        )

    assert embedder.calls == []
    found = repository_status(sessions, repo_id)
    assert found is not None
    assert (found.status, found.error) == (
        RepoStatus.FAILED,
        "repository has 7 chunks, more than the 6 allowed per job",
    )
    assert count(sessions, ChunkRow) == 0


async def test_a_job_over_the_token_budget_fails_before_embedding(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    repo_id = register_repository(sessions, URL, None)
    embedder = FakeEmbedder()

    with pytest.raises(BudgetExceededError, match=r"^repository needs \d+ tokens embedded, more "):
        await index_repository(
            repo_id,
            embedder=embedder,
            session_factory=sessions,
            limits=IngestLimits(worker_timeout=30.0, max_embedded_tokens=10),
            clone=clone,
        )

    assert embedder.calls == []
    found = repository_status(sessions, repo_id)
    assert found is not None
    assert found.status is RepoStatus.FAILED
    assert found.error is not None
    assert found.error.endswith("more than the 10 allowed per job")


async def test_stored_embeddings_do_not_count_against_the_token_budget(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    await ingest(sessions, clone)
    embedder = FakeEmbedder()
    repo_id = register_repository(sessions, URL, None)

    result = await index_repository(
        repo_id,
        embedder=embedder,
        session_factory=sessions,
        limits=IngestLimits(worker_timeout=30.0, max_embedded_tokens=1),
        clone=clone,
    )

    assert result.embedded == 0
    assert [text for call in embedder.calls for text in call] == []


async def test_vectors_are_stored_with_their_float32_values(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    clone, _ = local_clone(write_tree(tmp_path, FILES), "abc123")
    embedder = FakeEmbedder()

    await ingest(sessions, clone, embedder)

    expected = await embedder.embed_documents([text for call in embedder.calls for text in call])
    with sessions() as session:
        stored = {
            content: array("f", vector)
            for content, vector in session.execute(select(ChunkRow.content, ChunkRow.embedding))
            if vector is not None
        }
    assert stored == dict(zip(embedder.calls[0], expected, strict=True))


def test_the_eval_targets_fit_well_within_the_default_budget() -> None:
    # Measured on 2026-12-17 with the walker and chunkers at the commits of Open Decision 3:
    # chunks of all strategies, and tokens of their distinct contents.
    measured = {"h3 v2.0.8": (4_551, 1_270_733), "Starlette 1.10.0": (2_939, 622_404)}

    for chunks, tokens in measured.values():
        assert chunks * 4 < MAX_CHUNKS
        assert tokens * 3 < MAX_EMBEDDED_TOKENS


async def test_files_with_unusable_names_are_skipped_without_failing_the_job(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    files = {**FILES, ".gitignore": "*.log\n", "src/evil\u202e.py": "x = 1\n"}
    clone, _ = local_clone(write_tree(tmp_path, files), "abc123")
    (tmp_path / os.fsdecode(b"src/latin\xe9.md")).write_text("# Doc\n")

    result = await ingest(sessions, clone)

    assert result.skipped_paths == 2
    assert result.chunk_counts == {Strategy.NAIVE: 2, Strategy.MARKDOWN: 2, Strategy.AST: 3}
    with sessions() as session:
        assert set(session.scalars(select(ChunkRow.path))) == {"README.md", "src/main.py"}
        assert session.scalars(select(Repo.status)).one() == RepoStatus.DONE
