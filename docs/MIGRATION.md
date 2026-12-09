# Migrating apps from the hypha artifact manager to hypha-artifacts

Target apps: **bioimage.io** (collection `bioimage-io/bioimage.io`) and **RI-SCALE model-hub**
(collection `ri-scale/ai-model-hub`). Both use hypha's artifact manager over hypha-rpc and hypha's
HTTP URL shapes. Research snapshot: bioimage.io @ fd48573, model-hub @ 738527f (2026-12-09).

## What they rely on (and status)

| Need | Where |
|---|---|
| `GET /{ws}/artifacts/{alias}`, `/children?pagination=true` → `{items,total}`, `/files/` → `[{name,type,size}]`, `/files/{p}?version=&use_proxy=`, `/create-zip-file?version=` | hypha-compatible router (`compat.py`) |
| artifact-manager methods (create/edit/commit/read/list/list_files/get_file/put_file/put_file_start_multipart/put_file_complete_multipart/remove_file/discard/delete/duplicate/reset_stats/set_secret/get_secret) | HTTP-RPC shim `/{ws}/services/artifact-manager/{method}` |
| `order_by` with `<`/`>` suffix; `stage` = true/false/"all"/"stage"; `pagination` with total | list semantics |
| alias templates `{animal_adjective}-{animal}`, `{uuid}`, collection `id_parts` | alias generation |
| `edit(stage, version:"new")` → new-version staging | edit |
| permission code `rd+`; `contributor_permission_keys` | permission map |
| `get_file(version=)` presigned for old versions / stage | presign |
| public admission (any signed-in user, collection grants `@`) | mesh policy `allow_any_user` |
| `reset_stats` route | route |
| git smart-HTTP + LFS (model-hub "contribute via git push") | NOT YET — use presigned/multipart upload |
| Zenodo `publish`, approve/reject | NOT YET — apps use edit+commit conventions |

Scenario tests replaying both apps' real workflows: `tests/test_app_scenarios.py`.

## How an app switches

1. Point the app's artifact base URL at this server (`https://<host>/<ws>/artifacts/...` keeps working).
2. Replace hypha-rpc `artifact_manager.<method>(**kw)` with
   `POST https://<host>/public/services/artifact-manager/<method>` and a JSON body `kw`
   (`Authorization: Bearer <mesh token>`). Return values are the same shapes.
3. For a public community site, set `"allow_any_user": true` in the mesh access policy and give
   the collection `config.permissions = {"*": "r", "@": "r+", "<reviewer>": "rw+"}`.

Behaviour notes (all hypha parity): the creator of an artifact holds `*` on it; `rw+` cannot
`reset_stats` (needs `*`); `download_weight` given at upload becomes `config.download_weights`
at commit; `mode=OR` searches are refused (400) rather than silently treated as AND; deleting
a collection with children needs `recursive=true`; deleting a single version is not supported.
Files are proxied by default (`COMPAT_USE_PROXY`); `use_proxy=false` redirects to presigned S3.
