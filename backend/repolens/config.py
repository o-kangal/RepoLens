"""Application settings, read only from the environment."""

from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from repolens.ingest.pipeline import MAX_CHUNKS, MAX_EMBEDDED_TOKENS
from repolens.ingest.walker import (
    MAX_IGNORE_BYTES,
    MAX_IGNORE_PATTERN_CHARS,
    MAX_IGNORE_PATTERNS,
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="REPOLENS_", env_ignore_empty=True)

    debug: bool = False
    allowed_hosts: Annotated[list[str], NoDecode] = ["localhost", "127.0.0.1"]
    """Host names the API answers, comma-separated in the environment; the API listens on
    127.0.0.1 only, so other names (DNS rebinding) are refused."""
    max_index_jobs: int = Field(default=2, gt=0)
    """Index jobs that may run at once in the process."""
    database_url: SecretStr | None = None
    embedding_model: str = "voyage-code-4"
    voyage_api_key: SecretStr | None = None
    rerank_model: str = "rerank-3"
    """Voyage reranker, used when a request asks for reranking."""
    worker_timeout_seconds: float = Field(default=300.0, gt=0)
    """Wall-clock limit for each step of indexing that runs in a worker process (walking the
    files, chunking them); a slower job fails."""
    ignore_file_max_bytes: int = Field(default=MAX_IGNORE_BYTES, gt=0)
    ignore_max_patterns: int = Field(default=MAX_IGNORE_PATTERNS, gt=0)
    ignore_pattern_max_chars: int = Field(default=MAX_IGNORE_PATTERN_CHARS, gt=0)
    """Limits for each ``.gitignore`` in an indexed repository; one over a limit fails the job."""
    max_chunks_per_job: int = Field(default=MAX_CHUNKS, gt=0)
    max_embedded_tokens_per_job: int = Field(default=MAX_EMBEDDED_TOKENS, gt=0)
    """Budget per indexing job: chunks of all strategies, and tokens of the new chunk contents
    sent to the embedder. A job over either fails before anything is embedded."""

    llm_provider: Literal["anthropic", "openai", "azure_openai"] = "anthropic"
    llm_model: str | None = None
    """Model name, or the deployment name on Azure OpenAI. Anthropic has a default."""
    llm_models: Annotated[list[str], NoDecode] = []
    """Further models a query may choose, comma-separated in the environment."""
    llm_refusal_fallback: bool = True
    """Anthropic only: let the API retry a safety refusal on a fallback model."""
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    azure_openai_endpoint: str | None = None
    azure_openai_api_key: SecretStr | None = None
    azure_openai_api_version: str | None = None

    @field_validator("allowed_hosts", "llm_models", mode="before")
    @classmethod
    def _split_commas(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value
