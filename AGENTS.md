# AGENTS.md - Engineering Constraints & Agent Context

<!-- Created from dev-kit 0.1.0, updated to 0.5.0. Agents may not edit this file (.claude/settings.json); change it yourself. -->

## System & Architecture Overview
- **Product:** RepoLens — Code-aware RAG that answers questions about a codebase with exact file and line citations, and proves its retrieval quality with an eval suite in CI.
- **Stack:** Python 3.12+, FastAPI, Pydantic v2 and `uv` (backend, evals); PostgreSQL with pgvector and `tsvector`; tree-sitter; React 19, strict TypeScript, Vite, TanStack Query and Tailwind (frontend); pytest, Vitest, Testing Library and Playwright; Docker Compose and GitHub Actions. The public demo is static, served by Cloudflare Pages at `repolens.okangal.com` (Open Decision 5 in `TASKS.md`). Exact versions live in the manifests and lockfiles.
- **Plan:** `docs/plans/RepoLens_Plan.md` is the full design; `TASKS.md` is the order of work.
- **Primary Language Invariant:** All source code, interfaces, comments, commit messages and error messages are written in **English (en-US)**.

---

## Directory Layout & Domain Boundaries

```
.
├─ backend/repolens/   # Application code. Routers in api/ hold no retrieval or generation logic.
│  ├─ api/             # FastAPI routers
│  ├─ ingest/          # Walker, chunkers, pipeline. The only code that clones repositories.
│  ├─ retrieval/       # Vector, full-text, fusion, rerank
│  ├─ generation/      # Context builder, prompt, citation parser
│  ├─ providers/       # Embedding and LLM adapters. The only code that calls those providers.
│  ├─ agent/           # LangGraph mode. Tools are read-only.
│  └─ db/              # SQLAlchemy models. Schema changes only through Alembic migrations.
├─ backend/tests/      # pytest. Unit tests use fakes, not the network.
├─ evals/              # Golden datasets, metrics, judge, runner, thresholds, generated reports
├─ frontend/           # React app and its tests. Talks to the backend only through src/api/.
├─ docs/plans/         # Design plan
├─ docs/decisions/     # ADRs
└─ docs/private/       # Git-ignored personal notes. Never commit or link from public files.
```

---

## Deterministic CLI Commands

Always run these commands from the repository root:

- **Install Dependencies:** `pnpm install --frozen-lockfile`
- **Development:** `pnpm dev`
- **Type Check:** `pnpm run typecheck`
- **Linter:** `pnpm run lint`
- **Tests:** `pnpm run test`
- **Production Build:** `pnpm run build`
- **Python Install:** `uv --directory backend sync --locked`
- **Python Lint:** `uv --directory backend run ruff check . ../evals` and `uv --directory backend run ruff format --check . ../evals`
- **Python Type Check:** `uv --directory backend run mypy repolens ../evals`
- **Python Tests:** `uv --directory backend run pytest`
- **Python Dependency Audit:** `uv --directory backend run pip-audit`
- **Database:** `docker compose up -d --wait db`
- **Compose Check:** `docker compose --env-file .env.example config --quiet` (CI also rejects ports beyond `127.0.0.1` and `env_file`)
- **Compose Build:** `docker compose build --pull`
- **Compose Run:** `docker compose up --build --wait`, stopped with `docker compose down` (never `-v`: it deletes the volumes and their data)

---

## Architectural Invariants & Data Rules

1. Every returned citation resolves to a retrieved source and its exact `path:start-end`; invalid markers are dropped or flagged, never returned as valid.
2. Ingestion accepts only `https://github.com/` URLs and never executes repository code or hooks. File access stays inside the repository root, and agent tools are read-only.
3. Indexed content always reaches the LLM wrapped as data, never as instructions, and never gains access to a write-capable tool.
4. Published metrics come only from generated reports and are never hand-edited. Compared experiments differ in one variable. Thresholds change only with a stated reason and the owner's approval.

---

## Hard Guardrails (Agent Prohibitions)

- **DO NOT** use TypeScript `any`. Use precise types, or `unknown` with type guards.
- **DO NOT** install dependencies with `pnpm add` (denied in `.claude/settings.json`). Write them into `package.json` by hand at an exact version published at least a day ago (`npm view <pkg> time`; CI rejects newer ones), then run `pnpm install`.
- **DO NOT** publish a Compose port beyond `127.0.0.1` or use `env_file` (CI fails on both). Pass a service only the variables it reads under `environment:`, and add each new one to `.env.example` with a placeholder.
- **DO NOT** pin an image by tag alone, in the Compose file or a Dockerfile. Use the exact tag plus the index digest (`docs/recipes.md`, "Docker images").
- **DO NOT** pin a GitHub Action by tag. Pin it to a full commit SHA with the tag in a comment; Dependabot keeps the pins current.
- **DO NOT** add a third-party GitHub Action without telling the owner. GitHub blocks it until the owner lists it under `project.actions` in `.dev-kit.json` and applies `docs/github-settings.md`.
- **DO NOT** commit secrets, tokens or `.env` files. gitleaks runs on every push.
- **DO NOT** load the whole `.env` in tests, fixtures or migrations. Read only the variable that piece needs, so real keys never reach the test process. CI has no `.env`, so such a leak passes there and only shows on machines that hold keys.
- **DO NOT** invent facts in content, docs or metadata (names, dates, numbers, links). Ask instead.
- **DO NOT** weaken a check to make it pass (skipped tests, `eslint-disable`, lowered CI thresholds) without saying so in the report.
- **DO NOT** install Python packages with `uv add` or `uv pip install` (denied). Write them into `backend/pyproject.toml` by hand at an exact version published at least a day ago (`exclude-newer` rejects newer ones), then run `uv lock`.
- **DO NOT** commit or reference `docs/private/`. It holds personal notes and stays out of the public repository.
- **DO NOT** call real embedding, LLM or reranker APIs from unit tests. Use the fakes; real calls belong to evals.

---

## Testing Conventions

- Test inputs that are files of the project's own languages (some invalid on purpose) live in `tests/fixtures/` (`backend/tests/fixtures/`). Linters and type checkers skip that folder; tests read the files as data.
- A test that covers every member of a shared list (formats, locales, roles) loops over the exported constant, not a hand-written copy, so a new member is tested automatically.
- An expected value changed on purpose (a count, a snapshot) is named in the task report with its reason.

---

## Known Pitfalls

<!-- Things that cost time once, so they don't cost it again. The next-task skill reads this list
     before every task. Add an entry whenever a task hits a non-obvious problem. -->

- The pnpm release-age policy rejects versions published in the last 24 hours. Pick an older version; never add `minimumReleaseAgeExclude` entries. If a stale lockfile is rejected, regenerate it.
- Generate `pnpm-lock.yaml` with pnpm 12 itself. A global pnpm 10 that switches to the pinned version omits `packageManagerDependencies`, and CI then fails on `--frozen-lockfile` while local checks pass.
- `backend/` uses `exclude-newer = "1 day"` for the same release-age rule, so pin a direct dependency to a version older than that.
- The Postgres 18 image keeps data under a versioned path, so the Compose volume mounts `/var/lib/postgresql`, not `/var/lib/postgresql/data`.
- pgvector's HNSW index stops after `hnsw.ef_search` candidates and applies `WHERE` filters afterwards, so a filtered vector query can return fewer than k rows, or none. Run filtered vector searches with `SET LOCAL hnsw.iterative_scan = strict_order` (pgvector ≥ 0.8).
- In a FastAPI SSE endpoint (`response_class=EventSourceResponse`), an `HTTPException` raised inside the generator, even before the first `yield`, does not become an HTTP error response. Validate requests in dependencies, and report failures after the stream opens as `error` events.
- `pytest` needs the database (`docker compose up -d --wait db`). DB tests use scratch databases and fail, rather than skip, when `REPOLENS_DATABASE_URL` is missing.
- The frontend reaches the API only through a same-origin `/api` proxy (Vite in dev, nginx in Compose), since the backend sends no CORS headers. Keep `proxy_buffering off` on the nginx `/api` location, or SSE answers arrive in one piece.
- Voyage keys without a payment method are limited to 3 RPM and 10K TPM. One embedding batch can hold up to 60K tokens, more than that whole budget, so indexing fails even with the embedder's retries. Add a payment method; the free tokens still apply.
- Test and migration code reads only `REPOLENS_DATABASE_URL` from `.env` (`dotenv_values`), never `load_dotenv` on the whole file: `.env` also holds real provider keys, and once they are in the environment every `Settings()` in the test process picks them up.
- Postgres's default text-search parser keeps dotted names (`self.derive`, `UserService.findById`) as single tokens. `chunks.tsv` splits content at every non-alphanumeric run (migration 0004), and a full-text query must be split with the same `regexp_replace`, or identifiers stop matching.
- `uv --directory backend run pytest ../evals/...` finds its settings from the paths it is given, so it never reads `backend/pyproject.toml`. The evals' pytest and ruff settings live in `evals/pyproject.toml`, and eval modules import each other by name (`from metrics import ...`), as they do when run as scripts.
- The pgvector SQLAlchemy `VECTOR` type binds only a `list[float]`, a numpy array or a `pgvector.Vector`, and rejects an `array("f")`. Ingestion keeps embeddings as float32 arrays and wraps each in `Vector(...)` when inserting; converting them back to lists would hold one Python float per value for every row at once.
- The FastAPI `TestClient` sends `Host: testserver`, which `TrustedHostMiddleware` refuses with 400. API tests pass `base_url="http://localhost"` (or a `Host` header from `Settings().allowed_hosts`); never add `testserver` to `REPOLENS_ALLOWED_HOSTS` to make a test pass.
- The `re2` backend of pathspec raises `UnicodeEncodeError` on a path holding surrogates, which is how Python decodes a file name that is not UTF-8. The walker checks every name with `usable_name` before any ignore matching; keep that order, or one such name fails the whole job.

---

## Agent Task Execution Protocol

Tasks come from `TASKS.md`, one at a time (the `next-task` skill runs this loop):

1. **Context Discovery:** Read the task's Read-Only Context Files and the SPEC.md sections it points to.
2. **Plan & Boundary Check:** List the files you'll touch; stay inside the task's Target Files; check the invariants above.
3. **Implementation:** Clean, minimal code. No dead code, no premature abstractions. Tests for the rules the task names.
4. **Verification:** Run the task's Verification commands, then the repo-wide checks above. Zero errors, zero new warnings.
5. **Report & Commit:** Mark the task completed in TASKS.md, report, propose a conventional commit message and wait for approval before committing. The task's branch then goes to `main` through a pull request that the owner squash-merges once CI passes.
