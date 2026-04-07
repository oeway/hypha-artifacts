# Hypha Artifacts — Progress

## Patterns

- **uv** is the Python package manager (not pip). Use `uv run pytest` to run tests, `uv pip install` to install.
- **Docker containers** for test infra: MinIO on random port, `pgvector/pgvector:pg16` on random port. Fixtures in `tests/conftest.py`.
- **pgvector extension** may not be available in basic PostgreSQL — handle gracefully (separate transaction for CREATE EXTENSION).
- **JSON cast to String**: Use `cast(ArtifactModel.manifest, String)` instead of `.cast(str)` for PostgreSQL compatibility.
- **JWT auth**: `JWT_SECRET` and `ADMIN_TOKEN` set via env vars. Admin token = raw string, user tokens = HS256 JWT.
- **SQLModel + async**: `async_sessionmaker` with `expire_on_commit=False`. Always `await session.close()` in finally block.

---

## 2026-03-16 — Phase 1-4: Package skeleton + Auth + ArtifactModel + Controller + Routes + Tests

### What was implemented
- **Package structure**: `hypha_artifacts/` with `__init__.py`, `models.py`, `auth.py`, `database.py`, `artifact.py`, `s3.py`, `routes.py`, `main.py`
- **pyproject.toml**: hatchling build, all core dependencies (fastapi, sqlmodel, aiobotocore, python-jose, asyncpg, etc.)
- **Models**: `UserInfo`, `ScopeInfo`, `UserPermission` ported from `hypha.core`
- **Auth**: JWT token generation/parsing (HS256), admin token auth, scope parsing, FastAPI dependency injection
- **Database**: Async SQLAlchemy + PostgreSQL, pgvector extension (optional)
- **ArtifactModel**: Full SQLModel table with all fields from hypha (id, workspace, alias, manifest, staging, versions, config, secrets, parent-child relationships)
- **ArtifactController**: Complete CRUD (create, read, edit, commit, delete, list, search), file ops (put_file, get_file, remove_file, list_files), presigned URLs, multipart upload
- **S3Controller**: MinIO/S3 operations — upload, download (streaming), delete, list, presigned URLs, multipart
- **FastAPI routes**: All endpoints under `/api/` — auth, workspace artifacts CRUD, file upload/download, presigned URLs, multipart, search
- **Permission system**: Ported from hypha — permission expansion (n/l/r/rw/*), artifact-level + parent + workspace fallback
- **Staging system**: Dict-based staging with _intent (new_version/edit_version), commit workflow

### Files created
- `hypha-artifacts/pyproject.toml`
- `hypha-artifacts/README.md`
- `hypha-artifacts/PLAN.md`
- `hypha-artifacts/hypha_artifacts/__init__.py`
- `hypha-artifacts/hypha_artifacts/models.py`
- `hypha-artifacts/hypha_artifacts/auth.py`
- `hypha-artifacts/hypha_artifacts/database.py`
- `hypha-artifacts/hypha_artifacts/artifact.py`
- `hypha-artifacts/hypha_artifacts/s3.py`
- `hypha-artifacts/hypha_artifacts/routes.py`
- `hypha-artifacts/hypha_artifacts/main.py`
- `hypha-artifacts/tests/__init__.py`
- `hypha-artifacts/tests/conftest.py`
- `hypha-artifacts/tests/test_artifact.py`

### Test results
- **18 tests passing** covering: auth tokens, artifact CRUD, staging+commit, edit, delete, list, collections with children, file upload/download/delete/list, staged files, presigned URLs, search, permissions, health check
- Docker MinIO + PostgreSQL containers used as fixtures

### Learnings for future iterations
- Removed `shortuuid` and `hrid` dependencies — use stdlib `uuid` instead for simplicity
- pgvector CREATE EXTENSION must be in a separate transaction from table creation
- `cast(column, String)` not `.cast(str)` for PostgreSQL JSON to text casting
- FastAPI `on_event` is deprecated, should migrate to lifespan handlers

### What's next (Phase 5-9)
1. ~~**Phase 5**: Vector search (pgvector integration) — port PgVectorSearchEngine~~ ✅
2. **Phase 6**: Git storage mode (dulwich) — port S3GitRepo, branching, PRs
3. **Phase 7**: Port remaining tests from hypha test_artifact.py (comprehensive scenarios)
4. **Phase 8**: Remix integration — proxy endpoints, Helm chart S3 config
5. **Phase 9**: Dockerfile, Helm subchart, GCP deployment

---

## 2026-03-16 — Phase 5: Vector Search (pgvector integration)

### What was implemented
- **PgVectorSearchEngine**: Full port from `hypha/pgvector.py` — partition-by-dimension approach with collection registry, automatic IVFFlat indexing, adaptive probes
- **Vector operations**: create/delete/list collections, add/remove/get/list/search vectors
- **Distance metrics**: cosine, L2, inner product — all working with score normalization
- **Filter system**: exact match, range `[min,max]`, and operators: `$in`, `$like`, `$gt`, `$gte`, `$lt`, `$lte`, `$ne`, `$regex`, `$all` (array containment)
- **Pagination**: offset/limit with optional total count
- **Text embedding support**: fastembed integration (optional dependency)
- **HTTP endpoints**: 9 new routes under `/api/vectors/` — collections CRUD, vectors CRUD, search
- **Integration**: wired into `main.py` create_app, injected into routes

### Files created/modified
- **Created**: `hypha_artifacts/pgvector.py` (PgVectorSearchEngine, ~420 lines)
- **Created**: `tests/test_pgvector.py` (16 tests — 11 direct engine + 5 HTTP endpoint)
- **Modified**: `hypha_artifacts/main.py` — creates PgVectorSearchEngine, passes to router
- **Modified**: `hypha_artifacts/routes.py` — 9 new vector endpoints
- **Modified**: `tests/conftest.py` — switched to `pgvector/pgvector:pg16` Docker image, added `vector_engine` fixture
- **Modified**: `pyproject.toml` — added numpy to core dependencies

### Test results
- **34 tests passing** (18 artifact + 16 pgvector)
- Direct engine tests: collection CRUD, vector add/search/update/remove/paginate, filters (basic+advanced), distance metrics, multi-dimension, dimension validation
- HTTP endpoint tests: collection create/list, vectors add/search/get/list/remove/delete

### Learnings
- Use `pgvector/pgvector:pg16` Docker image instead of `postgres:16-alpine` — comes with pgvector extension pre-installed
- Partition-by-dimension: parent table per dimension, child partition per collection — efficient multi-collection support
- `manifest JSONB` field enables flexible filtering with all SQL operators on nested JSON
- IVFFlat probes should be set per-query via `SET ivfflat.probes = N`

### What's next
1. **Phase 6**: Git storage mode (dulwich) — port S3GitRepo, branching, PRs
2. ~~**Phase 7**: Port remaining tests from hypha test_artifact.py~~ ✅ (partial)
3. ~~**Phase 8**: Remix integration — proxy endpoints, Helm chart S3 config~~ ✅
4. **Phase 9**: Dockerfile, Helm subchart, GCP deployment

---

## 2026-03-16 — Phase 7 (partial): Advanced features + 24 new tests

### What was implemented
- **Controller methods**: `discard_changes()`, `get_secret()`, `set_secret()`, advanced manifest filter system
- **Manifest filters**: `$like` (wildcard ILIKE), `$in` (JSONB ?| array), `$all` (JSONB @> containment), `$and`/`$or` (logical combinators)
- **New routes**: `POST /{ws}/artifacts/{alias}/discard`, `GET/PUT /{ws}/artifacts/{alias}/secrets`, `POST /search` (body with filters)
- **24 new tests** in `tests/test_advanced.py` covering versioning, discard, secrets, manifest filters, permissions, file edge cases

### Files created/modified
- **Created**: `tests/test_advanced.py` (24 tests)
- **Modified**: `hypha_artifacts/artifact.py` — added discard, secrets, filter methods (~120 lines)
- **Modified**: `hypha_artifacts/routes.py` — added discard, secrets, POST search endpoints

### Test results
- **58 tests passing** (18 artifact + 16 pgvector + 24 advanced)
- **349 remix tests still passing**

### Learnings
- Staging intent: `create(stage=True)` → `new_version`, `edit(stage=True)` → `edit_version`
- PostgreSQL JSONB operators: `@>` for containment, `?|` for any-of-array, `->>` for text extraction

### What's next
1. **Phase 6**: Git storage mode (dulwich) — complex, lower priority
2. **Phase 9**: Build Docker image, deploy to GCP
3. More test porting: file remove lifecycle, download weight, zip endpoints

---

## 2026-03-16 — Phase 8: Remix Integration

### What was implemented
- **Remix proxy routes** (`src/routes/files.ts`): Room artifacts/files and agent personal artifacts/files, with auth + membership checks
- **Config**: `ARTIFACT_MANAGER_URL` + `ARTIFACT_MANAGER_TOKEN` env vars in remix
- **Helm chart**: Sidecar container config for artifact manager in deployment.yaml, S3/DB/auth config in values.yaml
- **Dockerfile**: Multi-stage Python 3.11 slim build for hypha-artifacts
- **6 new remix tests**: 503 behavior when not configured, auth checks

### Files created/modified
- **Created**: `src/routes/files.ts`, `test/files.test.ts`, `hypha-artifacts/Dockerfile`
- **Modified**: `src/config.ts`, `src/index.ts`, `helm/remix/values.yaml`, `helm/remix/templates/deployment.yaml`, `helm/remix/values-amun.yaml`

### Test results
- **349 remix tests passing** (343 existing + 6 new)
- **34 hypha-artifacts tests passing**

### What's next
1. **Phase 6**: Git storage mode (dulwich) — port S3GitRepo, branching, PRs
2. **Phase 7**: Port remaining tests from hypha test_artifact.py
3. **Phase 9**: Build Docker image, deploy to GCP

---

## 2026-03-16 — File operations upgrade + 13 new tests

### What was implemented
- **`get_version_index()` helper**: Centralized version resolution — None/latest/stage/named/numeric, staging intent handling
- **Staging-aware `remove_file()`**: _remove markers for committed files, direct S3 delete for staging-session files
- **Enhanced `list_files()`**: stage, include_pending, offset/limit pagination, _remove filtering, download weight merging
- **Download weight tracking in `get_file()`**: Uses `config.download_weights` dict, silent mode
- **Correct version index in `put_file()`**: Uses get_version_index() for proper S3 paths

### Files modified
- `hypha_artifacts/artifact.py` — added get_version_index(), rewrote remove_file/list_files/get_file/put_file
- `hypha_artifacts/routes.py` — added query params (stage, include_pending, offset, limit, silent), ValueError handling
- `tests/test_file_ops.py` — 13 new tests (created)

### Test results
- **71 tests passing** (18 + 16 + 24 + 13)
- **349 remix tests still passing**

### Learnings
- S3 list_files returns `{"path": ..., "size": ..., "last_modified": ...}` — key is `"path"`, not `"name"`
- `_generate_artifact_data` converts internal dict staging back to list format for API
- edit(stage=True) creates edit_version intent (updates current version), create(stage=True) creates new_version intent

---

## 2026-03-16 — Children endpoint, ZIP download, staged-read fix + 19 new tests

### What was implemented
- **Collection children endpoint**: `GET /{ws}/artifacts/{alias}/children` with keyword filtering, pagination, graceful missing parent handling
- **ZIP streaming download**: `GET /{ws}/artifacts/{alias}/zip` using `stream-zip` (`async_stream_zip` + `NO_COMPRESSION_32`). Selective files, binary integrity, download weights, Content-Length
- **S3 helpers**: `stream_file()` (chunked async generator), `head_file()` (size/metadata)
- **Fixed `read()` stage**: Now overlays `staging["manifest"]` when `stage=True`
- **19 new tests**: children CRUD, ZIP (all/selective/nested/empty/binary/header), multipart HTTP, staging isolation, permissions, cross-workspace isolation

### Files created/modified
- **Created**: `tests/test_children_zip.py` (19 tests)
- **Modified**: `hypha_artifacts/artifact.py` — added `list_children()`, `create_zip_stream()`, `_calculate_zip_size()`, fixed `read()` stage param
- **Modified**: `hypha_artifacts/routes.py` — added children and ZIP download routes
- **Modified**: `hypha_artifacts/s3.py` — added `stream_file()`, `head_file()`
- **Modified**: `pyproject.toml` — added `stream-zip` dependency

### Test results
- **90 tests passing** (18 artifact + 16 pgvector + 24 advanced + 13 file ops + 19 children/zip)
- **349 remix tests still passing**

### Learnings
- `stream-zip` `NO_COMPRESSION_32`: ZIP size = sum of (30+name + data + 16 + 46+name) per file + 22 EOCD
- `read()` must overlay `staging["manifest"]` when `stage=True` — hypha's behavior
- `list_children` should return `[]` for missing parents (not 404) — matches hypha behavior

---

## 2026-03-16 — Version management + permission tests + deprecation fix

### What was implemented
- **FastAPI lifespan migration**: Replaced deprecated `on_event("startup")`/`on_event("shutdown")` with `lifespan` async context manager. Eliminates deprecation warnings.
- **16 versioning tests** (`tests/test_versioning.py`): create staged/unstaged, commit lifecycle, custom version naming, edit_version vs new_version intent, version index resolution, HTTP commit endpoints
- **16 permission tests** (`tests/test_permissions.py`): permission expansion, artifact-level overrides, wildcard/anonymous/authenticated/@, parent collection inheritance, workspace fallback, create/delete access control, HTTP auth

### Files created/modified
- **Created**: `tests/test_versioning.py` (16 tests), `tests/test_permissions.py` (16 tests)
- **Modified**: `hypha_artifacts/main.py` — lifespan context manager

### Test results
- **122 tests passing** (18 artifact + 16 pgvector + 24 advanced + 13 file ops + 19 children/zip + 16 versioning + 16 permissions)
- **349 remix tests still passing**

### What's next
1. **Phase 6**: Git storage mode (dulwich) — lower priority
2. **Phase 9**: Dockerfile build, GCP deployment
3. More test porting: file I/O format tests, search/ordering edge cases

---

## 2026-03-16 — Duplicate artifact + set_parent endpoints + 12 tests

### What was implemented
- **`ArtifactController.duplicate()`**: Full artifact duplication — copies manifest, config (no secrets), all S3 files. Supports target workspace/parent, overwrite, stage mode.
- **`ArtifactController.set_parent()`**: Re-parent artifacts. Same-workspace validation, circular dependency prevention, auto-marks parents as collections.
- **`S3Controller.copy_artifact_files()`**: Efficient server-side S3 object copy.
- **HTTP routes**: `POST /{ws}/artifacts/{alias}/duplicate`, `PUT /{ws}/artifacts/{alias}/parent`
- **Fix**: Removed redundant `pytestmark` from test_permissions.py (asyncio_mode=auto makes it unnecessary, and it caused warnings on sync tests)

### Files created/modified
- **Created**: `tests/test_duplicate_parent.py` (12 tests)
- **Modified**: `hypha_artifacts/artifact.py` — added duplicate(), set_parent() methods
- **Modified**: `hypha_artifacts/routes.py` — added duplicate and parent routes
- **Modified**: `hypha_artifacts/s3.py` — added copy_artifact_files()
- **Modified**: `tests/test_permissions.py` — removed pytestmark

### Test results
- **134 tests passing** (122 + 12 new)
- **349 remix tests still passing**

### Learnings
- Use `source.versions` (not `source.manifest`) to check if artifact was committed — staged artifacts have manifests but empty versions
- `asyncio_mode = "auto"` auto-detects async tests; global `pytestmark` is redundant and warns on sync functions
- Test fixture pattern: create local `headers` fixture from `admin_token` when needed

### What's next
1. **Phase 6**: Git storage mode (dulwich) — lower priority
2. **Phase 9**: Dockerfile build, GCP deployment

---

## 2026-03-16 — Remix proxy routes expansion + cleanup

### What was implemented
- **10 new remix proxy routes** for discard, duplicate, set_parent, children, zip — both room and agent endpoints
- **ZIP uses redirect** to artifact manager (avoids proxying large binary streams)
- **Cleaned unused imports** in auth.py and s3.py

### Files modified
- `src/routes/files.ts` — 10 new route handlers (~190 lines)
- `hypha_artifacts/auth.py` — removed unused `timegm` import
- `hypha_artifacts/s3.py` — removed unused `os`, `formatdate`, `Response` imports

### Test results
- **134 hypha-artifacts tests passing**
- **349 remix tests passing**
- **tsc clean** (no type errors)

### What's next
1. **Phase 9**: Build Docker image, push to registry, deploy to GCP
2. More edge case tests if needed
3. Phase 6: Git storage mode (lower priority)

---

## 2026-03-16 — Remix proxy hardening + read() silent param

### What was implemented
- **`read()` silent param**: Added `silent: bool = False` to `ArtifactController.read()` — skips view_count increment when True. Route updated with query param.
- **Remix proxy overhaul**: Error handling (502 on unreachable), extracted auth helpers, 14 new routes (secrets, multipart, search), ZIP streaming proxy (was redirect), full query param forwarding, presigned-url permission fix
- **Docker image**: Verified build succeeds

### Files modified
- `hypha_artifacts/artifact.py` — read() silent param
- `hypha_artifacts/routes.py` — read_artifact silent query param
- `src/routes/files.ts` — complete rewrite with all improvements

### Test results
- **134 hypha-artifacts tests passing**
- **349 remix tests passing**
- **tsc clean** (no type errors)

### What's next
1. **Phase 9**: Build Docker image, push to registry, deploy to GCP
2. More edge case tests if needed
3. Phase 6: Git storage mode (lower priority)

---
