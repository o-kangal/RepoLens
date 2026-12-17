"""FastAPI application."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2
from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from repolens.api.deps import Services
from repolens.api.health import router as health_router
from repolens.api.query import router as query_router
from repolens.api.repos import router as repos_router
from repolens.api.search import router as search_router
from repolens.config import Settings
from repolens.db.session import create_db_engine, create_session_factory
from repolens.ingest.pipeline import IndexJobs, IngestLimits, fail_interrupted_jobs
from repolens.ingest.walker import IgnoreLimits
from repolens.providers.embeddings import VoyageEmbedder
from repolens.providers.llm import create_llms
from repolens.retrieval.rerank import VoyageReranker

logger = logging.getLogger(__name__)

_STATE_CHANGING = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class CrossSiteGuard:
    """Refuse state-changing requests that a browser marks as coming from another site.

    Browsers send ``Sec-Fetch-Site`` on every request; ``cross-site`` means a page on another
    site sent it, such as a form or script that tries to start jobs on this local API.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] in _STATE_CHANGING
            and Headers(scope=scope).get("sec-fetch-site") == "cross-site"
        ):
            response = JSONResponse({"detail": "cross-site requests are refused"}, 403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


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
                index_jobs=IndexJobs(resolved.max_index_jobs),
            )
            yield
        engine.dispose()

    application = FastAPI(title="RepoLens", debug=resolved.debug, lifespan=lifespan)
    # The last middleware added runs first: an unknown Host is refused before anything else.
    application.add_middleware(CrossSiteGuard)
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=resolved.allowed_hosts)
    application.include_router(health_router)
    application.include_router(repos_router)
    application.include_router(search_router)
    application.include_router(query_router)
    return application


app = create_app()
