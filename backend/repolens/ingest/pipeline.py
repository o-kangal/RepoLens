"""Ingestion: clone, walk, chunk with each strategy, embed, store under ``(url, commit_sha)``.

A repository row exists from the moment indexing is requested, with status ``running``. It ends as
``done`` with its chunks, or as ``failed`` with an error message and no chunks.
"""

import asyncio
import logging
import multiprocessing
import threading
import traceback
import uuid
from array import array
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from functools import partial
from multiprocessing.connection import Connection

from pgvector import Vector
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, sessionmaker

from repolens.db.models import EMBEDDING_DIMENSION, Repo, RepoStatus
from repolens.db.models import Chunk as ChunkRow
from repolens.ingest.ast_chunker import chunk_ast
from repolens.ingest.chunk import Chunk, Strategy
from repolens.ingest.clone import (
    Checkout,
    CloneError,
    GitHubRepository,
    InvalidRepositoryError,
    clone_github,
    parse_github_url,
    validate_ref,
)
from repolens.ingest.markdown import chunk_markdown
from repolens.ingest.naive import chunk_naive
from repolens.ingest.walker import (
    MAX_FILES,
    FileLimitExceededError,
    IgnoreFileError,
    IgnoreLimits,
    Language,
    SourceFile,
    walk_repository,
)
from repolens.providers.embeddings import Embedder, EmbeddingError

type Clone = Callable[[GitHubRepository, str | None], AbstractAsyncContextManager[Checkout]]

INTERRUPTED_MESSAGE = "indexing was interrupted by a restart"
INTERNAL_ERROR_MESSAGE = "indexing failed because of an internal error"
# Defaults well above the eval targets: h3 v2.0.8 has 4,551 chunks and 1.27 million tokens to
# embed, Starlette 1.10.0 has 2,939 chunks and 0.62 million.
MAX_CHUNKS = 25_000
MAX_EMBEDDED_TOKENS = 5_000_000


class WorkerTimeoutError(Exception):
    """A step run in a worker process did not finish within its time limit."""


class BudgetExceededError(Exception):
    """A job needs more chunks or embedded tokens than its budget allows."""


@dataclass(frozen=True, slots=True)
class IngestLimits:
    """Bounds on the work one indexing job may do, from the settings."""

    worker_timeout: float
    """Seconds each CPU-bound step (walking the files, chunking them) may take."""
    ignore: IgnoreLimits = field(default_factory=IgnoreLimits)
    max_chunks: int = MAX_CHUNKS
    """Chunks of all strategies together."""
    max_embedded_tokens: int = MAX_EMBEDDED_TOKENS
    """Tokens of the distinct chunk contents sent to the embedder; stored ones are not counted."""


# Failures whose message is safe and useful to show; anything else is reported generically.
_REPORTED_ERRORS = (
    InvalidRepositoryError,
    CloneError,
    FileLimitExceededError,
    IgnoreFileError,
    EmbeddingError,
    WorkerTimeoutError,
    BudgetExceededError,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IngestResult:
    repo_id: uuid.UUID
    url: str
    commit_sha: str
    chunk_counts: dict[Strategy, int]
    embedded: int
    """Distinct chunk contents sent to the embedder."""
    reused: int
    """Distinct chunk contents whose stored embedding was reused."""
    skipped_paths: int
    """Files and directories skipped because their name is unusable as a path."""


def register_repository(
    session_factory: sessionmaker[Session], url: str, ref: str | None
) -> uuid.UUID:
    """Validate the request and record the repository as running.

    Raises ``InvalidRepositoryError`` for a URL or ref that is not accepted, before anything is
    stored.
    """
    repository = parse_github_url(url)
    if ref is not None:
        validate_ref(ref)
    with session_factory.begin() as session:
        repo = Repo(url=repository.url, ref=ref, status=RepoStatus.RUNNING)
        session.add(repo)
        session.flush()
        return repo.id


class JobLimitError(Exception):
    """As many index jobs as allowed are already running in this process."""


class DuplicateJobError(Exception):
    """An index job for the same repository is already running."""

    def __init__(self, url: str, running: uuid.UUID) -> None:
        super().__init__(f"{url} is already being indexed by job {running}")
        self.running = running


class IndexJobs:
    """The index jobs running in this process: at most ``limit`` at once, one per repository.

    Requests are handled in a thread pool and jobs finish on the event loop, so a lock guards
    the registry. Jobs left running by an earlier process are failed at startup, so this
    process's registry covers every running job.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._running: dict[str, uuid.UUID] = {}

    def start(self, session_factory: sessionmaker[Session], url: str, ref: str | None) -> uuid.UUID:
        """Register a repository as running and reserve a job slot for it.

        Raises ``InvalidRepositoryError``, ``DuplicateJobError`` or ``JobLimitError`` before
        anything is stored.
        """
        repository = parse_github_url(url)
        with self._lock:
            running = self._running.get(repository.url)
            if running is not None:
                raise DuplicateJobError(repository.url, running)
            if len(self._running) >= self._limit:
                raise JobLimitError(
                    f"{self._limit} index jobs are already running; try again when one finishes"
                )
            repo_id = register_repository(session_factory, url, ref)
            self._running[repository.url] = repo_id
            return repo_id

    def finish(self, repo_id: uuid.UUID) -> None:
        with self._lock:
            self._running = {url: job for url, job in self._running.items() if job != repo_id}


async def run_index_job(
    repo_id: uuid.UUID,
    *,
    embedder: Embedder,
    session_factory: sessionmaker[Session],
    limits: IngestLimits,
    jobs: IndexJobs,
    clone: Clone = clone_github,
) -> None:
    """Background entry point: index the repository and log, rather than raise, a failure.

    The job's slot in ``jobs`` is released however it ends.
    """
    try:
        await index_repository(
            repo_id,
            embedder=embedder,
            session_factory=session_factory,
            limits=limits,
            clone=clone,
        )
    except Exception:
        logger.exception("indexing repository %s failed", repo_id)
    finally:
        jobs.finish(repo_id)


async def index_repository(
    repo_id: uuid.UUID,
    *,
    embedder: Embedder,
    session_factory: sessionmaker[Session],
    limits: IngestLimits,
    clone: Clone = clone_github,
    max_files: int = MAX_FILES,
    chunker: Callable[[list[SourceFile]], list[Chunk]] | None = None,
) -> IngestResult:
    """Index a registered repository and mark it done; on failure mark it failed and re-raise.

    Walking the files and chunking them each run in a worker process that is killed after
    ``limits.worker_timeout`` seconds, so a slow repository fails its own job and never stalls
    the event loop. A job over its chunk or token budget fails before anything is embedded.
    ``chunker`` replaces
    ``chunk_files`` in tests; it must be a module-level function, since the worker imports it.

    The temporary clone is always removed, and a failure stores no chunks.
    """
    try:
        return await _index(
            repo_id,
            embedder=embedder,
            session_factory=session_factory,
            clone=clone,
            max_files=max_files,
            limits=limits,
            chunker=chunker or chunk_files,
        )
    except Exception as exc:
        message = str(exc) if isinstance(exc, _REPORTED_ERRORS) else INTERNAL_ERROR_MESSAGE
        await asyncio.to_thread(_mark_failed, session_factory, repo_id, message)
        raise


def fail_interrupted_jobs(session_factory: sessionmaker[Session]) -> int:
    """Mark repositories left running by a previous process as failed; return how many."""
    with session_factory.begin() as session:
        failed = session.scalars(
            update(Repo)
            .where(Repo.status == RepoStatus.RUNNING)
            .values(status=RepoStatus.FAILED, error=INTERRUPTED_MESSAGE)
            .returning(Repo.id)
        )
        return len(failed.all())


async def _index(
    repo_id: uuid.UUID,
    *,
    embedder: Embedder,
    session_factory: sessionmaker[Session],
    clone: Clone,
    max_files: int,
    limits: IngestLimits,
    chunker: Callable[[list[SourceFile]], list[Chunk]],
) -> IngestResult:
    if embedder.dimension != EMBEDDING_DIMENSION:
        raise ValueError(
            f"embedder dimension {embedder.dimension} does not match the "
            f"{EMBEDDING_DIMENSION}-dimension embedding column"
        )
    url, ref = await asyncio.to_thread(_load_request, session_factory, repo_id)
    repository = parse_github_url(url)
    async with clone(repository, ref) as checkout:
        walk = partial(walk_repository, max_files=max_files, ignore_limits=limits.ignore)
        walked = await asyncio.to_thread(
            run_in_worker, walk, checkout.root, timeout=limits.worker_timeout, step="walking files"
        )
        commit_sha = checkout.commit_sha

    chunk_all = partial(_chunk_within_budget, chunker, max_chunks=limits.max_chunks)
    chunks = await asyncio.to_thread(
        run_in_worker, chunk_all, walked.files, timeout=limits.worker_timeout, step="chunking"
    )
    stored = await asyncio.to_thread(
        _stored_embeddings,
        session_factory,
        embedder.model,
        {chunk.content_hash for chunk in chunks},
    )
    missing: dict[str, Chunk] = {}
    for chunk in chunks:
        if chunk.content_hash not in stored:
            missing.setdefault(chunk.content_hash, chunk)
    tokens = sum(chunk.token_count for chunk in missing.values())
    if tokens > limits.max_embedded_tokens:
        raise BudgetExceededError(
            f"repository needs {tokens} tokens embedded, more than the "
            f"{limits.max_embedded_tokens} allowed per job"
        )
    vectors = await embedder.embed_documents([chunk.content for chunk in missing.values()])
    embeddings = stored | dict(zip(missing, vectors, strict=True))

    await asyncio.to_thread(
        _store, session_factory, repo_id, url, commit_sha, chunks, embeddings, embedder.model
    )
    return IngestResult(
        repo_id=repo_id,
        url=url,
        commit_sha=commit_sha,
        chunk_counts=dict(Counter(chunk.strategy for chunk in chunks)),
        embedded=len(missing),
        reused=len(stored),
        skipped_paths=walked.skipped_paths,
    )


def chunk_files(files: Iterable[SourceFile]) -> list[Chunk]:
    """Chunk every file with every strategy.

    The AST strategy covers the same files as the naive one, so the two differ only in how they
    chunk: code by syntax tree, documentation by its Markdown heading sections.
    """
    chunks: list[Chunk] = []
    for source in files:
        chunks.extend(chunk_naive(source))
        if source.language is Language.MARKDOWN:
            sections = chunk_markdown(source)
            chunks.extend(sections)
            chunks.extend(replace(section, strategy=Strategy.AST) for section in sections)
        else:
            chunks.extend(chunk_ast(source))
    return chunks


def run_in_worker[T, R](function: Callable[[T], R], argument: T, *, timeout: float, step: str) -> R:
    """Run ``function(argument)`` in a fresh process and return its result or raise its error.

    The process is killed once ``timeout`` seconds have passed without a result, and the step
    fails with ``WorkerTimeoutError``. A thread would not do: pure Python and ``re`` work holds
    the GIL, so it would stall the event loop all the same. This call blocks; run it in a thread.
    """
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_work, args=(function, argument, sender), daemon=True)
    process.start()
    sender.close()  # the worker holds the only sending end, so its exit ends ``recv``
    try:
        if not receiver.poll(timeout):
            raise WorkerTimeoutError(f"{step} took longer than {timeout:g} seconds")
        try:
            succeeded, outcome = receiver.recv()
        except EOFError:
            process.join()
            raise RuntimeError(f"{step} worker exited with code {process.exitcode}") from None
        if not succeeded:
            raise outcome
        result: R = outcome
        return result
    finally:
        process.kill()
        process.join()
        receiver.close()


def _work[T, R](function: Callable[[T], R], argument: T, sender: Connection) -> None:
    """Send ``(True, result)``, or ``(False, error)`` with the worker's traceback as a note."""
    try:
        outcome: tuple[bool, R | Exception] = (True, function(argument))
    except Exception as exc:
        exc.add_note(f"in the worker process:\n{traceback.format_exc()}")
        outcome = (False, exc)
    sender.send(outcome)
    sender.close()


def _chunk_within_budget(
    chunker: Callable[[list[SourceFile]], list[Chunk]],
    files: list[SourceFile],
    *,
    max_chunks: int,
) -> list[Chunk]:
    """Chunk in the worker and check the count there, so an oversized result is never sent."""
    chunks = chunker(files)
    if len(chunks) > max_chunks:
        raise BudgetExceededError(
            f"repository has {len(chunks)} chunks, more than the {max_chunks} allowed per job"
        )
    return chunks


def _stored_embeddings(
    session_factory: sessionmaker[Session], model: str, hashes: set[str]
) -> dict[str, array[float]]:
    """Embeddings already stored for these hashes, from the same model only."""
    if not hashes:
        return {}
    with session_factory() as session:
        rows = session.execute(
            select(ChunkRow.content_hash, ChunkRow.embedding)
            .where(ChunkRow.content_hash.in_(hashes), ChunkRow.embedding_model == model)
            .ext(distinct_on(ChunkRow.content_hash))
        )
        return {
            content_hash: array("f", vector) for content_hash, vector in rows if vector is not None
        }


def _load_request(
    session_factory: sessionmaker[Session], repo_id: uuid.UUID
) -> tuple[str, str | None]:
    with session_factory() as session:
        row = session.execute(select(Repo.url, Repo.ref).where(Repo.id == repo_id)).one()
        return row.url, row.ref


def _mark_failed(session_factory: sessionmaker[Session], repo_id: uuid.UUID, message: str) -> None:
    with session_factory.begin() as session:
        session.execute(
            update(Repo).where(Repo.id == repo_id).values(status=RepoStatus.FAILED, error=message)
        )


def _store(
    session_factory: sessionmaker[Session],
    repo_id: uuid.UUID,
    url: str,
    commit_sha: str,
    chunks: list[Chunk],
    embeddings: dict[str, array[float]],
    model: str,
) -> None:
    """Mark the repository done with its chunks, in one transaction.

    An earlier index of the same ``(url, commit_sha)`` is replaced: its row and chunks are deleted.
    """
    with session_factory.begin() as session:
        session.execute(
            delete(Repo).where(Repo.url == url, Repo.commit_sha == commit_sha, Repo.id != repo_id)
        )
        session.execute(
            update(Repo)
            .where(Repo.id == repo_id)
            .values(
                commit_sha=commit_sha, status=RepoStatus.DONE, error=None, indexed_at=func.now()
            )
        )
        if chunks:
            session.execute(
                insert(ChunkRow),
                [
                    {
                        "id": uuid.uuid4(),
                        "repo_id": repo_id,
                        "strategy": chunk.strategy.value,
                        "path": chunk.path,
                        "language": chunk.language.value,
                        "symbol": chunk.symbol,
                        "kind": chunk.kind.value,
                        "start_line": chunk.start_line,
                        "end_line": chunk.end_line,
                        "content": chunk.content,
                        "token_count": chunk.token_count,
                        "content_hash": chunk.content_hash,
                        # pgvector's Vector keeps the float32 array; a list would hold one
                        # Python float per value for every row at once.
                        "embedding": Vector(embeddings[chunk.content_hash].tolist()),
                        "embedding_model": model,
                    }
                    for chunk in chunks
                ],
            )


@dataclass(frozen=True, slots=True)
class RepositoryStatus:
    id: uuid.UUID
    url: str
    ref: str | None
    commit_sha: str | None
    status: RepoStatus
    error: str | None
    chunk_counts: dict[Strategy, int]
    """Stored chunks per strategy, zero for strategies without chunks."""


def repository_status(
    session_factory: sessionmaker[Session], repo_id: uuid.UUID
) -> RepositoryStatus | None:
    with session_factory() as session:
        repo = session.get(Repo, repo_id)
        if repo is None:
            return None
        counts = session.execute(
            select(ChunkRow.strategy, func.count())
            .where(ChunkRow.repo_id == repo_id)
            .group_by(ChunkRow.strategy)
        )
        stored = {Strategy(strategy): count for strategy, count in counts}
        return RepositoryStatus(
            id=repo.id,
            url=repo.url,
            ref=repo.ref,
            commit_sha=repo.commit_sha,
            status=RepoStatus(repo.status),
            error=repo.error,
            chunk_counts={strategy: stored.get(strategy, 0) for strategy in Strategy},
        )
