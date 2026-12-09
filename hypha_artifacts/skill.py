"""Agent Skill documentation served at /SKILL.md and /REFERENCE.md.

Follows the Agent Skills format (https://agentskills.io/specification.md), like hypha's
skills endpoint. To stay in sync with the code:

- REFERENCE.md and the endpoint table in SKILL.md are GENERATED at request time from the
  live FastAPI route table: path, method, auth mode (from the handler's dependencies),
  query parameters, and body keys (scanned from the handler source).
- The hand-written guide may only reference endpoints that exist: tests/test_skill.py
  fails if any ``METHOD /path`` in the guide does not match a live route, or if any live
  route is missing from SKILL.md.
- The access policy section is rendered from the running hypha-mesh access config.
"""

from __future__ import annotations

import inspect
import re
from typing import Dict, List, Optional

from fastapi import FastAPI
from fastapi.routing import APIRoute

SKILL_NAME = "hypha-artifacts"
SKILL_VERSION = "1.0.0"

# Routes that are infrastructure, not part of the agent-facing API.
_HIDDEN = {"/health", "/SKILL.md", "/REFERENCE.md", "/"}

_BODY_KEY = re.compile(r"""body(?:\.get\(\s*|\[\s*)["']([A-Za-z_][A-Za-z0-9_]*)["']""")


def _auth_mode(route: APIRoute) -> str:
    names = {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}
    if "get_current_user" in names:
        return "required"
    if "get_optional_user" in names:
        return "optional"
    return "none"


def _body_keys(route: APIRoute) -> List[str]:
    try:
        src = inspect.getsource(route.endpoint)
    except (OSError, TypeError):
        return []
    seen: Dict[str, None] = {}
    for k in _BODY_KEY.findall(src):
        seen.setdefault(k, None)
    # required fields read via _need(body, "a", "b", …)
    for call in re.findall(r"_need\(\s*body\s*,([^)]*)\)", src):
        for k in re.findall(r"""["']([A-Za-z_][A-Za-z0-9_]*)["']""", call):
            seen.setdefault(k, None)
    return list(seen)


def _iter_api_routes(routes, depth: int = 0):
    """Yield APIRoutes, descending into router wrappers (newer FastAPI keeps included
    routers as lazy wrapper objects instead of flattening them into app.routes)."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield r
        elif depth < 5:
            for attr in ("routes", "router", "original_router"):
                inner = getattr(r, attr, None)
                if inner is None:
                    continue
                inner_routes = inner if isinstance(inner, (list, tuple)) else getattr(inner, "routes", None)
                if inner_routes:
                    yield from _iter_api_routes(inner_routes, depth + 1)
                    break


def route_table(app: FastAPI) -> List[dict]:
    rows = []
    seen = set()
    for r in _iter_api_routes(app.routes):
        if r.path in _HIDDEN or not r.include_in_schema:
            continue
        key = (r.path, tuple(sorted(r.methods)))
        if key in seen:
            continue
        seen.add(key)
        doc = inspect.getdoc(r.endpoint) or ""
        rows.append({
            "methods": sorted(m for m in r.methods if m != "HEAD"),
            "path": r.path.replace(":path", ""),
            "summary": doc.split("\n")[0].strip(),
            "doc": doc,
            "auth": _auth_mode(r),
            "query": [p.name for p in r.dependant.query_params],
            "body": _body_keys(r),
        })
    return rows


def _md_table(rows: List[dict]) -> str:
    out = ["| Method | Path | Auth | Summary |", "|---|---|---|---|"]
    for r in rows:
        out.append(f"| {','.join(r['methods'])} | `{r['path']}` | {r['auth']} | {r['summary']} |")
    return "\n".join(out)


def render_reference(app: FastAPI, base_url: str) -> str:
    parts = [
        f"# hypha-artifacts API reference\n",
        f"Generated from the running server's route table — always current. Base URL: `{base_url}`.\n",
        "Auth: `required` = send `Authorization: Bearer <token>`; `optional` = anonymous callers "
        "only see what grants `*`; an INVALID token is always a 401 (never a silent downgrade).\n",
    ]
    for r in route_table(app):
        parts.append(f"## {','.join(r['methods'])} `{r['path']}`\n")
        parts.append(f"Auth: **{r['auth']}**\n")
        if r["query"]:
            parts.append("Query: " + ", ".join(f"`{q}`" for q in r["query"]) + "\n")
        if r["body"]:
            parts.append("JSON body keys: " + ", ".join(f"`{b}`" for b in r["body"]) + "\n")
        if r["doc"]:
            parts.append(r["doc"] + "\n")
    return "\n".join(parts)


def _policy_section(mesh_config) -> str:
    if mesh_config is None:
        return ("This server does not accept hypha-mesh tokens (mesh auth disabled); "
                "use a token issued by its operator.\n")
    lines = [
        f"- Identity provider: `{mesh_config.auth_url}` (hypha-mesh / Mycolab). "
        f"Tokens are verified there; results are cached for ~{int(mesh_config.cache_ttl)}s, "
        "so a revoked token stops working within that window.",
    ]
    if mesh_config.allowed_orgs:
        lines.append("- Admitted organizations: " + ", ".join(f"`{o}`" for o in mesh_config.allowed_orgs))
    if mesh_config.allowed_users:
        lines.append(f"- Plus {len(mesh_config.allowed_users)} individually admitted collaborator(s).")
    if mesh_config.require_service_scope:
        lines.append(f"- Tokens MUST be minted for service `{mesh_config.service_id}` "
                     f"(`myco token create --service {mesh_config.service_id}`).")
    if mesh_config.org_workspaces:
        lines.append("- Workspace rights granted by org membership:")
        for org, grants in mesh_config.org_workspaces.items():
            g = ", ".join(f"`{w}`: `{p}`" for w, p in grants.items())
            lines.append(f"  - `{org}` → {g}")
    lines.append("- Every admitted user is admin (`a`) of their personal workspace `ws-user-<mesh-user-id>`.")
    lines.append("- `GET /auth/whoami` shows exactly what YOUR token grants.")
    return "\n".join(lines) + "\n"


def render_skill(app: FastAPI, base_url: str, mesh_config=None, content_suffix: str = "") -> str:
    b = base_url.rstrip("/")
    service_id = getattr(mesh_config, "service_id", "hypha-artifacts")
    site = (f"`https://<workspace>--<alias>{content_suffix}/` (each site is its own browser origin)"
            if content_suffix else f"`{b}/view/<workspace>/<alias>/`")
    return f"""---
name: {SKILL_NAME}
description: Manage lab data on the KTH S3 file system through the hypha-artifacts HTTP API — create datasets/collections, upload and download files (multipart for large data), version with stage/commit, search, share with org:<slug> permissions, serve static sites. Authenticates with a hypha-mesh (Mycolab) token. Use for any data/file management at {b}.
license: MIT
metadata:
  version: {SKILL_VERSION}
  server_url: {b}
---

# hypha-artifacts — data management on KTH S3

**Server:** `{b}` · plain HTTP + JSON (no SDK needed) · full generated reference: [`{b}/REFERENCE.md`]({b}/REFERENCE.md)

Files live on the KTH S3 object store; metadata (manifest, permissions, versions) in PostgreSQL.
This server shares its storage with the Hypha server at hypha.aicell.io — artifacts created
here are the same artifacts there (listings there may lag ≤60 s behind writes here).

Humans: open [{b}]({b}) in a browser — sign in with Hypha, browse and preview files, and
generate a scoped credential for an agent (it comes with ready-to-paste instructions).

## 1. Authenticate

Use a hypha-mesh (Mycolab) token as a Bearer token:

```bash
# mint a token that can ONLY be used for this service (recommended for agents/scripts)
export TOKEN=$(myco token create --service {service_id} --expires-in 2592000)
curl -H "Authorization: Bearer $TOKEN" {b}/auth/whoami
```

Who may use this server:

{_policy_section(mesh_config)}
`?token=<token>` also works on GET/HEAD (handy for links and `<img src>`) — prefer the header,
URLs end up in logs and browser history.

## 2. Concepts

- **Workspace** — a namespace (`aicell-lab`, `ws-user-<id>`, …). Your rights per workspace come
  from your token (`r`, `rw`, `a`); see `/auth/whoami`.
- **Artifact** — `workspace/alias`: a `manifest` (your metadata, JSON), a `config`
  (`permissions`, …), `secrets` (never returned by reads), files, and `versions`.
  `type: "collection"` makes it a container whose **children** inherit its permissions.
- **Staging** — every change to files is made on a stage, then `commit`ted as a version:
  - `create … "stage": true` → upload files → `commit` → version `v0`.
  - Edit a committed artifact with `"stage": true` → upload → `commit` (edits the latest version
    in place) or `discard` (the committed bytes are restored exactly).
  - Read old versions with `?version=v0`; staged (uncommitted) content with `?stage=true`.
- **Permissions** — `config.permissions` maps a principal to a code:
  principals `*` (everyone, incl. anonymous), `@` (any signed-in user), `<user-id>`,
  `org:<slug>` (all members of a hypha-mesh org; capped at `rw`);
  codes `n` none · `l` list · `l+` list+create drafts · `r` read · `r+` read+add files/children ·
  `rw` read/write · `rw+` · `*` owner (incl. delete, secrets). The creator gets `*`.
  Anything not granted is invisible: list/search only return what you may see.

## 3. Common workflows

### Create a dataset, upload, commit

```bash
B={b}; H="Authorization: Bearer $TOKEN"; WS=aicell-lab
curl -sX POST $B/artifacts/$WS -H "$H" -H 'content-type: application/json' \\
  -d '{{"alias":"my-dataset","type":"dataset","manifest":{{"name":"My dataset","description":"…"}},"stage":true}}'
curl -sX PUT "$B/files/$WS/my-dataset/raw/cells.tif?stage=true" -H "$H" --data-binary @cells.tif   # ≤200 MB
curl -sX POST $B/artifacts/$WS/my-dataset/commit -H "$H" -H 'content-type: application/json' -d '{{"comment":"initial"}}'
```

### Large files (> 200 MB, up to TBs): multipart straight to S3

```python
import httpx, os
from concurrent.futures import ThreadPoolExecutor
B, H, WS, A = "{b}", {{"Authorization": f"Bearer {{os.environ['TOKEN']}}"}}, "aicell-lab", "my-dataset"
path = "big.zarr.zip"; size = os.path.getsize(path)
with httpx.Client(headers=H, timeout=600) as c:
    st = c.post(f"{{B}}/artifacts/{{WS}}/{{A}}/multipart/start", json={{"file_path": path, "size": size}}).json()
    uid, part, n = st["upload_id"], st["part_size"], st["part_count"]          # server picks part_size
    urls = {{}}
    for i in range(1, n + 1, 1000):                                            # ≤ 1000 URLs per call
        urls |= c.post(f"{{B}}/artifacts/{{WS}}/{{A}}/multipart/urls", json={{"file_path": path, "upload_id": uid,
                        "part_numbers": list(range(i, min(i + 1000, n + 1))), "expires_in": 86400}}).json()["urls"]
    def put(k):                                                                # direct to S3, no auth header
        with open(path, "rb") as f:
            f.seek((k - 1) * part)
            r = httpx.put(urls[str(k)], content=f.read(part), timeout=3600)
        r.raise_for_status(); return {{"part_number": k, "etag": r.headers["etag"]}}
    with ThreadPoolExecutor(8) as ex:
        parts = list(ex.map(put, range(1, n + 1)))
    c.post(f"{{B}}/artifacts/{{WS}}/{{A}}/multipart/complete",
           json={{"file_path": path, "upload_id": uid, "parts": parts}}).raise_for_status()
```

- Resume after an interruption: `POST /artifacts/{{workspace}}/{{alias}}/multipart/parts` with
  `{{"file_path", "upload_id"}}` lists the parts already stored — upload only the missing ones.
- Give up: `POST /artifacts/{{workspace}}/{{alias}}/multipart/abort` (frees the stored parts).
- Limits: ≤ 10000 parts, 5 MiB–5 GiB each (last part may be smaller); part URLs live ≤ 24 h.
- A single presigned PUT also works up to 5 GB: `POST /artifacts/{{workspace}}/{{alias}}/presigned-url` with
  `{{"file_path": "x", "method": "put_object"}}` (only `get_object`/`put_object` are signed).

### Read, list, download

```bash
curl -s $B/artifacts/$WS/my-dataset -H "$H"                       # metadata
curl -s "$B/files/$WS/my-dataset?prefix=raw/" -H "$H"             # list files: recursive, [{{path,size,last_modified}}]
curl -s "$B/files/$WS/my-dataset?delimiter=/&prefix=raw/&limit=1000&cursor=" -H "$H" -D -   # ONE folder level (+dirs);
#   next page: repeat with cursor=<X-Next-Cursor response header> until the header is absent (constant cost per page)
curl -s "$B/files/$WS/my-dataset/raw/cells.tif" -H "$H" -H "Range: bytes=0-1048575" -o head.bin  # partial read (206)
curl -sL $B/files/$WS/my-dataset/raw/cells.tif -H "$H" -o cells.tif
curl -sL "$B/artifacts/$WS/my-dataset/zip" -H "$H" -o my-dataset.zip   # whole artifact (or ?file=a&file=b)
curl -sX POST $B/artifacts/$WS/my-dataset/presigned-url -H "$H" -H 'content-type: application/json' \\
  -d '{{"file_path":"raw/cells.tif","expires_in":3600}}'           # shareable direct-S3 link
```

Active content (`.html`, `.svg`, `.xml`, `.js`, …) is always served as a download from the API host;
render websites with the static-site feature below.

### Organize: collections, children, moving, copying

```bash
curl -sX POST $B/artifacts/$WS -H "$H" -H 'content-type: application/json' \\
  -d '{{"alias":"imaging-2026","type":"collection","manifest":{{"name":"Imaging 2026"}}}}'
curl -sX POST $B/artifacts/$WS -H "$H" -H 'content-type: application/json' \\
  -d '{{"alias":"plate-01","parent_id":"'$WS'/imaging-2026","manifest":{{"name":"Plate 01"}},"stage":true}}'
curl -s "$B/artifacts/$WS/imaging-2026/children?limit=100&offset=0" -H "$H"
curl -sX PUT $B/artifacts/$WS/my-dataset/parent -H "$H" -H 'content-type: application/json' -d '{{"parent_id":"'$WS'/imaging-2026"}}'
curl -sX POST $B/artifacts/$WS/my-dataset/duplicate -H "$H" -H 'content-type: application/json' -d '{{"target_alias":"my-dataset-copy"}}'
```

To accept contributions into a collection, grant `r+` (add children/files) on it, e.g.
`{{"config":{{"permissions":{{"org:aicell-lab":"r+"}}}}}}`.

### Search and filter

```bash
curl -s "$B/search?keywords=cells,tif&type=dataset&limit=50" -H "$H"
curl -sX POST $B/search -H "$H" -H 'content-type: application/json' -d '{{
  "keywords": "segmentation",
  "filters": {{"type": "model", "manifest": {{"tags": {{"$all": ["2d","nuclei"]}}, "name": "*unet*"}}}},
  "order_by": "last_modified", "limit": 50}}'
curl -s "$B/artifacts/$WS?filters=%7B%22type%22%3A%22dataset%22%7D&order_by=last_modified" -H "$H"
```

Manifest filter operators: exact value, `*` wildcards, `$like`, `$in` (≤100), `$all` (≤100),
`$and` / `$or`; top-level `type`, `workspace`, `created_by`, and `download_count`/`view_count`
ranges (`$gt/$gte/$lt/$lte`). `order_by`: `created_at` (default), `last_modified`,
`download_count`, `view_count`. `limit` ≤ 1000 — page with `offset`.

### Edit, versions, discard

```bash
curl -sX PUT $B/artifacts/$WS/my-dataset -H "$H" -H 'content-type: application/json' \\
  -d '{{"manifest":{{"name":"My dataset (v2)"}},"stage":true}}'
curl -sX PUT "$B/files/$WS/my-dataset/notes.md?stage=true" -H "$H" --data-binary @notes.md
curl -sX POST $B/artifacts/$WS/my-dataset/discard -H "$H"            # …or commit
curl -sX DELETE $B/files/$WS/my-dataset/notes.md -H "$H"              # on a stage: removed at commit
curl -sX DELETE $B/artifacts/$WS/my-dataset -H "$H"                   # owner only; removes files too
```

### Share

```bash
# whole lab can read; one collaborator can write
curl -sX PUT $B/artifacts/$WS/my-dataset -H "$H" -H 'content-type: application/json' \\
  -d '{{"config":{{"permissions":{{"org:aicell-lab":"r","u-1a2b3c":"rw"}}}}}}'
# public (anonymous) read
curl -sX PUT $B/artifacts/$WS/my-dataset -H "$H" -H 'content-type: application/json' -d '{{"config":{{"permissions":{{"*":"r"}}}}}}'
```

### Delegate a narrower, short-lived token

```bash
curl -sX POST $B/auth/token -H "$H" -H 'content-type: application/json' \\
  -d '{{"workspace":"aicell-lab","permission":"r","expires_in":3600}}'
```

You can only delegate rights you hold (and never beyond your own expiry). Add `"name": "…"` to
label the key. Every delegated key is revocable:

```bash
curl -s $B/auth/keys -H "$H"                                   # your active keys (id, name, access, expiry)
curl -sX DELETE $B/auth/keys/<key_id> -H "$H"                  # revoke one (effective within ~30 s)
curl -sX POST $B/auth/keys/revoke-all -H "$H"                  # revoke all
```

Agent keys cannot mint or manage keys themselves.

### Static sites

```bash
curl -sX POST $B/artifacts/$WS/my-report/enable-view -H "$H" -H 'content-type: application/json' -d '{{"root_directory":"/"}}'
```

Served at {site}. Viewing is permission-checked like any read: grant `*: r` for a public site;
for a private one open the URL once with `?token=…` (it is swapped for a 1-hour cookie bound to
that site and removed from the URL). Disable with `POST /artifacts/{{workspace}}/{{alias}}/disable-view`.

### Secrets

`PUT /artifacts/{{workspace}}/{{alias}}/secrets` with the key/value map as the body, e.g.
`{{"API_KEY": "value"}}`; read back with `GET /artifacts/{{workspace}}/{{alias}}/secrets` (owner only).
Secrets are never included in reads/lists. `S3_*` keys (custom storage) are operator-only.

### Git-storage artifacts

Create with `"config": {{"storage": "git"}}`, then use the `/artifacts/{{workspace}}/{{alias}}/git/...`
endpoints: upload to the git stage (`PUT …/git/files/<path>?branch=main`), `POST …/git/commit`
`{{"message": "…"}}`, read (`GET …/git/files/<path>?version=<branch|sha>`), branches, pull requests
(`POST …/git/prs` `{{"title","source_branch","target_branch"}}`, reviews, merge) and
`POST …/git/diff` `{{"base","head"}}`.

### Apps written for hypha's artifact manager

The hypha URL shapes and `artifact-manager` methods work here unchanged, over plain HTTP:
`GET {b}/<ws>/artifacts/<alias>` (and `/children?pagination=true`, `/files/`, `/files/<path>`,
`/create-zip-file` under it), `POST {b}/<ws>/artifacts/<alias>/create-multipart-upload?path=&part_count=`
then `POST {b}/<ws>/artifacts/<alias>/complete-multipart-upload`,
and `POST {b}/public/services/artifact-manager/<method>` with the method's keyword arguments as a
JSON object (e.g. `create`, `edit`, `commit`, `put_file` → presigned PUT URL,
`put_file_start_multipart` → `{{upload_id, parts}}`, `list_files` with `dir_path`). Not available:
git smart-HTTP push and Zenodo publishing.

## 4. Errors and limits

| Status | Meaning |
|---|---|
| 400 | Invalid input (alias, path, filter, method) — the `detail` says which |
| 401 | Missing/invalid/expired/revoked token |
| 403 | Authenticated but not permitted (or not a member of an admitted org) |
| 404 | No such artifact/file/version |
| 409 | Alias already exists (use a new alias, or `overwrite: true` as the owner) |
| 413 | Body > 200 MB — use multipart |
| 503 | Identity provider unreachable — retry shortly |

Aliases: ≤ 64 chars of letters, digits, `-`, `_`, `.`. File paths: no `..`, no leading `/`,
no empty segments.

## 5. All endpoints

Generated from the running server (details: [`REFERENCE.md`]({b}/REFERENCE.md)):

{_md_table(route_table(app))}
"""


_GUIDE_ENDPOINT = re.compile(r"\b(GET|POST|PUT|DELETE)\s+`?(/[A-Za-z0-9_{}./\-]*)")


def guide_endpoint_mentions(markdown: str) -> List[tuple]:
    """(METHOD, path) pairs the prose/examples mention — used by the sync test."""
    return [(m, p.rstrip(".`")) for m, p in _GUIDE_ENDPOINT.findall(markdown)]
