# Hypha Artifacts — Standalone Artifact Manager

## Overview

A standalone Python (FastAPI) service extracted from the [hypha](https://github.com/amun-ai/hypha) artifact management system. Provides full-featured artifact/file management with S3 storage, PostgreSQL metadata, vector search, git integration, and workspace-scoped permissions — all exposed as HTTP endpoints (no hypha RPC dependency).

## Goals

1. **Standalone package**: `hypha-artifacts` Python package with `pyproject.toml`, installable and runnable independently.
2. **Keep every feature**: Files, search, vector DB, git storage, workspace isolation, permissions, versioning, branching, PRs, secrets, static site serving.
3. **HTTP-native**: All hypha service functions converted to FastAPI HTTP endpoints. No `imjoy-rpc` or `hypha-rpc` dependency.
4. **Simplified auth**: Admin token generates workspace/user tokens. No Auth0. Token-based permission model preserved (workspace scoping, permission codes: n/l/r/rw/rw+/*).
5. **Remix integration**: Workspaces map to remix room IDs. Agents/users get personal workspaces. S3 credentials passed via remix Helm chart values.

## Architecture

```
┌─────────────────────────────────────────────┐
│              hypha-artifacts                │
│  FastAPI HTTP Server                        │
│                                             │
│  /api/artifacts/*    — CRUD, search, list   │
│  /api/files/*        — upload, download,    │
│                        multipart, presigned │
│  /api/vectors/*      — add, search, remove  │
│  /api/auth/*         — token generation     │
│  /api/workspaces/*   — workspace management │
│                                             │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  │
│  │ S3/MinIO │  │PostgreSQL│  │ pgvector │  │
│  │ (files)  │  │(metadata)│  │ (search) │  │
│  └──────────┘  └──────────┘  └──────────┘  │
└─────────────────────────────────────────────┘
         ▲
         │ HTTP (presigned URLs, REST)
         ▼
┌─────────────────────────────────────────────┐
│              remix server                   │
│  Room files: proxy to artifact manager      │
│  Agent files: personal workspace            │
│  Helm: S3 creds + artifact-manager URL      │
└─────────────────────────────────────────────┘
```

## Source Files to Port

From `../hypha/hypha/`:

| Source | Target | Notes |
|--------|--------|-------|
| `artifact.py` | `hypha_artifacts/artifact.py` | Core: ArtifactModel, ArtifactController. Remove hypha store dependency, use direct SQLAlchemy async sessions. |
| `core/__init__.py` | `hypha_artifacts/models.py` | UserInfo, ScopeInfo, UserPermission models. Keep as-is. |
| `core/auth.py` | `hypha_artifacts/auth.py` | JWT token parse/generate. Remove Auth0, add admin-token endpoint for workspace token generation. |
| `local_auth.py` | (merge into auth.py) | Local JWT generation without Auth0. |
| `s3.py` (if exists) | `hypha_artifacts/s3.py` | S3 controller. Keep aiobotocore client. |
| `core/store.py` | `hypha_artifacts/store.py` | Database session management. Simplify: direct async SQLAlchemy, no Redis required (optional). |

## Phase Plan

### Phase 1: Package Skeleton & Database
- Create `pyproject.toml` with dependencies (fastapi, uvicorn, sqlmodel, aiobotocore, python-jose, pgvector, etc.)
- Set up project structure: `hypha_artifacts/` package
- Port `ArtifactModel` and database setup (async SQLAlchemy + PostgreSQL)
- Port `UserInfo`, `ScopeInfo`, `UserPermission` models
- Create `conftest.py` with Docker-based MinIO + PostgreSQL fixtures

### Phase 2: Auth System
- Port JWT token generation/parsing (no Auth0)
- Add `POST /api/auth/token` — admin generates workspace tokens
- Add `POST /api/auth/workspace-token` — workspace admin generates scoped tokens
- Middleware: extract UserInfo from Bearer token on every request
- Port permission checking logic (`_check_permissions`)

### Phase 3: Artifact CRUD
- Port `ArtifactController` core methods: create, read, edit, delete, list, search, commit, discard
- Expose as HTTP endpoints under `/api/{workspace}/artifacts/`
- Port staging system (flat + branched formats)
- Port parent-child relationships

### Phase 4: File Operations
- Port S3 controller (aiobotocore)
- `PUT /api/{workspace}/artifacts/{id}/files/{path}` — upload (direct + multipart)
- `GET /api/{workspace}/artifacts/{id}/files/{path}` — download (presigned URL redirect)
- `DELETE /api/{workspace}/artifacts/{id}/files/{path}` — remove
- `GET /api/{workspace}/artifacts/{id}/files/` — list files
- Multipart upload: start, upload parts, complete
- Streaming zip download for directories

### Phase 5: Vector Search
- Port pgvector integration
- `POST /api/{workspace}/artifacts/{id}/vectors` — add vectors
- `POST /api/{workspace}/artifacts/{id}/vectors/search` — search
- `DELETE /api/{workspace}/artifacts/{id}/vectors/{id}` — remove

### Phase 6: Git & Versioning
- Port git storage mode (dulwich)
- Port branching, PRs, code review
- Port version tagging and diff

### Phase 7: Tests
- Port all tests from `../hypha/tests/test_artifact.py`
- Adapt: replace `connect_to_server()` + RPC calls with HTTP client calls (httpx)
- Docker fixtures: MinIO (S3) + PostgreSQL (with pgvector extension)
- Ensure 100% feature parity

### Phase 8: Remix Integration
- Add S3 config to remix `src/config.ts` (S3_ENDPOINT, S3_ACCESS_KEY, S3_SECRET_KEY, S3_BUCKET, ARTIFACT_MANAGER_URL)
- Add S3 config to Helm `values.yaml` (generic, no hardcoded values)
- Add environment-specific S3 config to `values-amun.yaml` (GCP MinIO)
- Room files: remix proxies to artifact manager (workspace = room_id)
- Agent files: personal workspace per agent (workspace = agent_id)
- Endpoints in remix:
  - `GET/PUT/DELETE /rooms/:owner/:room/files/*` — proxy to artifact manager
  - `GET/PUT/DELETE /agents/me/files/*` — agent personal storage

### Phase 9: Deployment
- Dockerfile for hypha-artifacts
- Helm subchart or sidecar deployment alongside remix
- Connect to GCP cluster's existing S3 (MinIO) infrastructure
- Verify end-to-end: remix → artifact manager → S3 + PostgreSQL

## Key Design Decisions

1. **Workspace = Room**: Each remix room maps to an artifact workspace. Room members get appropriate permission levels.
2. **Agent personal workspace**: Each agent gets `{user}/{agent}` workspace for memory files, CLAUDE.md, etc.
3. **Presigned URLs**: File downloads use S3 presigned URLs (no proxying large files through the service).
4. **No Auth0**: Admin token (env var) generates workspace tokens. Simpler for agent-native auth.
5. **PostgreSQL required**: No SQLite fallback for production. pgvector extension required for search.
6. **Redis optional**: Use PostgreSQL LISTEN/NOTIFY for pub/sub if Redis unavailable (matching remix pattern).

## Configuration

```yaml
# Environment variables
ARTIFACT_DB_URL: "postgresql+asyncpg://user:pass@host:5432/artifacts"
S3_ENDPOINT: "https://s3.example.com"
S3_ACCESS_KEY: "minioadmin"
S3_SECRET_KEY: "minioadmin"
S3_BUCKET: "hypha-artifacts"
S3_REGION: "us-east-1"
ADMIN_TOKEN: "secret-admin-token"
JWT_SECRET: "jwt-signing-secret"
PORT: 8000
```
