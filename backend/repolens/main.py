"""FastAPI application."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2
from fastapi import FastAPI

from repolens.api.deps import Services
from repolens.api.health import router as health_router
from repolens.api.query import router as query_router
from repolens.api.repos import router as repos_router
from repolens.api.search import router as search_router
from repolens.config import Settings
from repolens.db.session import create_db_engine, create_session_factory
from repolens.ingest.pipeline import IngestLimits, fail_interrupted_jobs
from repolens.ingest.walker import IgnoreLimits
from repolens.providers.embeddings import VoyageEmbedder
from repolens.providers.llm import create_llms
from repolens.retrieval.rerank import VoyageReranker

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or Settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        engine = create_db_engine(resolved)
        session_factory = create_session_factory(engine)
        # Indexing jobs run inside this process, so any job still marked running was cut off.
        interrupted = await asyncio.to_thread(fail_interrupted_jobs, session_factory)
        if interrupted:
            logger.warning("marked %d interrupted indexing jobs as failed", interrupted)
        async with httpx2.AsyncClient() as http:
            key = resolved.voyage_api_key
            application.state.services = Services(
                session_factory=session_factory,
                embedder=VoyageEmbedder(http=http, api_key=key, model=resolved.embedding_model)
                if key is not None
                else None,
                llms=create_llms(resolved, http),
                reranker=VoyageReranker(http=http, api_key=key, model=resolved.rerank_model)
                if key is not None
                else None,
                ingest_limits=IngestLimits(
                    worker_timeout=resolved.worker_timeout_seconds,
                    ignore=IgnoreLimits(
                        max_bytes=resolved.ignore_file_max_bytes,
                        max_patterns=resolved.ignore_max_patterns,
                        max_pattern_chars=resolved.ignore_pattern_max_chars,
                    ),
                    max_chunks=resolved.max_chunks_per_job,
                    max_embedded_tokens=resolved.max_embedded_tokens_per_job,
                ),
            )
            yield
        engine.dispose()

    application = FastAPI(title="RepoLens", debug=resolved.debug, lifespan=lifespan)
    application.include_router(health_router)
    application.include_router(repos_router)
    application.include_router(search_router)
    application.include_router(query_router)
    return application


app = create_app()
