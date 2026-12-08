# hypha-artifacts

Standalone, HTTP-only artifact manager: S3 for files, PostgreSQL for metadata. Extracted from
[hypha](https://github.com/amun-ai/hypha)'s artifact manager. It doesn't depend on a running
hypha server, but can **share a hypha server's storage**: the same `artifacts` table and S3
layout, so both see the same data.

- Agent/user guide: `GET /SKILL.md` ([Agent Skills](https://agentskills.io) format). Full reference:
  `GET /REFERENCE.md`. Both are generated from the live route table, and `tests/test_skill.py`
  keeps them in sync with the code.
- Auth: admin token, its own HS256 JWTs (for service accounts / delegated tokens), and optionally
  **hypha-mesh / Mycolab** tokens, restricted to members of chosen orgs (see below).

## Web UI

`GET /` in a browser serves a small React app (`frontend/`, built into `hypha_artifacts/ui_dist`
by the Docker image). Agents and curl still get `SKILL.md` at `/`.

- **Sign in with Hypha.** This is the RFC 8628 device flow (`hypha_artifacts/web_login.py`). The
  `device_code` stays in an AES-GCM-sealed HttpOnly cookie and the refresh secret is discarded.
  Non-members are refused at sign-in.
- **File browser.** Built on [SVAR File Manager](https://svar.dev/react/filemanager/) (MIT). It goes
  workspace → artifact → child artifacts (`@alias`) and folders → files, with tree, table and card
  views, search, and an info pane.
- **In-browser rendering:**
  - images, video and audio stream from presigned URLs;
  - 16-bit, multi-page TIFF is decoded by utif with auto-contrast;
  - PDF is rendered with pdf.js;
  - markdown and notebooks are rendered with marked and DOMPurify;
  - CSV/TSV is parsed with papaparse;
  - JSON and code are highlighted with highlight.js;
  - HTML is shown in an empty-sandbox iframe, so it never runs scripts.
- **Agent access.** You choose workspaces and rights (at most what you hold) and get a delegated
  token with exactly those rights, plus ready-to-paste agent instructions.
- **Strict CSP:** only our own scripts run, there are no third-party loads at runtime (SVAR's icons
  and font are vendored by `frontend/scripts/vendor-svar-assets.sh`), and user content is never
  rendered as HTML on this origin.

```bash
cd frontend && npm ci && npm run build      # or: API=https://… npm run dev
```

## Run

```bash
uv run --extra all hypha-artifacts            # or: docker build -t hypha-artifacts .
```

| Env | Default | Meaning |
|---|---|---|
| `ARTIFACT_DB_URL` | `postgresql+asyncpg://…/artifacts` | metadata DB |
| `S3_ENDPOINT` / `S3_ACCESS_KEY` / `S3_SECRET_KEY` / `S3_REGION` | MinIO defaults | object store |
| `S3_BUCKET` / `S3_PREFIX` | `hypha-artifacts` / `artifacts` | keys are `{workspace}/{prefix}/{artifact_id}/v{n}/{path}` (hypha layout) |
| `S3_PUBLIC_ENDPOINT` | — | host presigned URLs are signed for (hypha's `ENDPOINT_URL_PUBLIC`) |
| `ARTIFACT_DB_MANAGE_SCHEMA` | `true` | `false` = **shared mode**: no DDL, no bucket creation; only verifies the table's columns at boot |
| `ENABLE_VECTORS` | `true` | pgvector endpoints; forced **off** in shared mode |
| `CUSTOM_S3_ENDPOINT_ALLOWLIST` | — | comma-separated hosts that per-artifact `S3_*` secrets may point at (https only) |
| `JWT_SECRET` | random | signs local tokens — set it (≥32 chars) in production |
| `ADMIN_TOKEN` | — | operator token |
| `MESH_ACCESS_CONFIG` / `MESH_ACCESS_CONFIG_JSON` | — | enables hypha-mesh auth (path / inline JSON) |
| `CONTENT_DOMAIN_SUFFIX` | — | e.g. `.artifact.example.org`: sites served at `{ws}--{alias}<suffix>`; `/view` on the API host redirects there |
| `PUBLIC_BASE_URL` | from request | base URL shown in SKILL.md |
| `CORS_ORIGINS` | `*` | comma-separated |
| `MAX_DELEGATED_TOKEN_TTL` | `86400` | max lifetime of non-admin `/auth/token` tokens |

## Sharing storage with a hypha server

Set `ARTIFACT_DB_MANAGE_SCHEMA=false` and point the DB/S3 settings at the hypha server's own
(`HYPHA_DATABASE_URI`, `ENDPOINT_URL`, `ENDPOINT_URL_PUBLIC`, bucket `hypha-workspaces`,
prefix `artifacts`). Compatibility:

- Per-artifact storage: an artifact whose (or whose parent's) secrets hold
  `S3_ACCESS_KEY_ID` + `S3_SECRET_ACCESS_KEY` lives on that S3, under `S3_PREFIX`. Same rules
  as hypha. The endpoint must be in `CUSTOM_S3_ENDPOINT_ALLOWLIST`. Only operators may set `S3_*`
  secrets.
- In-place staged edits back committed files up to `{id}/.stage_backup/`, the same location hypha
  uses, so a discard on either server restores them.
- `/view` is permission-checked like hypha's: `view_config` only configures rendering, it does not
  make anything public.
- hypha caches listings for ~60 s, so writes made here can take that long to appear there.
- Not supported in shared mode: hypha's vector collections (they live in hypha's own engine), and
  git operations on custom-S3 artifacts.

## hypha-mesh (Mycolab) auth

hypha-mesh tokens are verified by calling the mesh's
`POST /auth/token/service-access` endpoint (the mesh publishes no JWKS). It returns the user id
and the user's attested org memberships. Results are cached for `cache_ttl` seconds, which is
therefore the revocation window. Rejections are cached for 30 s, and outages are never cached.

```json
{
  "auth_url": "https://hypha.run",
  "service_id": "hypha-artifacts",
  "allowed_orgs": ["aicell-lab"],
  "allowed_users": [],
  "require_service_scope": false,
  "cache_ttl": 60,
  "org_workspaces": {"aicell-lab": {"aicell-lab": "rw"}},
  "user_workspaces": {},
  "user_aliases": {}
}
```

- Admission: a member of an `allowed_orgs` org, or listed in `allowed_users`. Share-link guests are
  refused. If the mesh does not attest orgs, access fails closed.
- Rights: `org_workspaces`/`user_workspaces` grant workspace permissions (`r`, `rw`, `a`). Every
  user is admin of `ws-user-<mesh-id>`. `user_aliases` links a mesh user to legacy ids that
  appear in `config.permissions`.
- Artifact ACLs also understand `org:<slug>` principals (capped at `rw`), as hypha-mesh does.
- `require_service_scope: true` accepts only tokens minted with `myco token create --service <service_id>`.

## Security model (summary)

- All reads are permission-checked. Anonymous callers only reach artifacts that grant `*`.
  `list`, `search` and `children` filter results in SQL; never-committed drafts need write access.
- Creating under a collection needs `attach`, overwriting needs owner rights, and re-parenting
  needs `edit` plus `attach`.
- Presigned URLs: only `get_object`/`put_object`, ≤ 24 h, with validated paths; PUTs go to the
  stage. Every S3 key path is validated (no `..`, no absolute paths, no control characters, no
  empty segments).
- Active content (`html`, `svg`, `xml`, `js`, …) downloads from `/files` as an attachment, with
  `nosniff` and a sandbox CSP. Sites render only on per-artifact subdomains. A `?token=` on a site
  is exchanged for a 1 h HttpOnly cookie bound to that artifact, which is not usable as a bearer
  token.
- `/auth/token` can never delegate more than the caller holds, and non-admin tokens last ≤ 24 h.
- 500 responses never echo internal errors.

## Test

```bash
MINIO_IMAGE=bitnamilegacy/minio:latest uv run --extra all --extra dev pytest -q   # needs Docker
```

`minio/minio` is no longer pullable from Docker Hub, so set `MINIO_IMAGE`.
