"""Regression tests for the 2026-12 security review (public deploy at artifact.aicell.io)."""

import pytest

from hypha_artifacts.auth import generate_token
from hypha_artifacts.s3 import S3Controller
from tests.conftest import make_token, make_user

OWNER_WS = "owner-ws"


def H(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def owner():
    return make_token("owner", OWNER_WS)


@pytest.fixture
def stranger():
    return make_token("stranger", "stranger-ws")


async def _artifact(client, token, alias, *, permissions=None, parent_id=None, body=b"secret", commit=True,
                    type="generic"):
    cfg = {"permissions": permissions} if permissions else None
    r = await client.post(f"/artifacts/{OWNER_WS}", json={
        "alias": alias, "manifest": {"name": alias}, "type": type, "config": cfg,
        "parent_id": parent_id, "stage": True}, headers=H(token))
    assert r.status_code == 200, r.text
    if body is not None:
        r = await client.put(f"/files/{OWNER_WS}/{alias}/data.txt?stage=true", content=body, headers=H(token))
        assert r.status_code == 200, r.text
    if commit:
        r = await client.post(f"/artifacts/{OWNER_WS}/{alias}/commit", json={}, headers=H(token))
        assert r.status_code == 200, r.text


# ── 1. Anonymous callers never bypass file permission checks ──────────────


async def test_anonymous_cannot_read_private_files(client, owner):
    await _artifact(client, owner, "private")
    r = await client.get(f"/files/{OWNER_WS}/private/data.txt")
    assert r.status_code == 403
    r = await client.get(f"/files/{OWNER_WS}/private")
    assert r.status_code == 403


async def test_anonymous_can_read_public_files(client, owner):
    await _artifact(client, owner, "public", permissions={"*": "r"})
    r = await client.get(f"/files/{OWNER_WS}/public/data.txt", follow_redirects=True)
    assert r.status_code == 200 and r.content == b"secret"


# ── 2. list / search only return what the caller may see ──────────────────


async def test_list_and_search_hide_private_artifacts(client, owner, stranger):
    await _artifact(client, owner, "hidden-one")
    await _artifact(client, owner, "shown-one", permissions={"*": "r"})
    for headers in ({}, H(stranger)):
        r = await client.get(f"/artifacts/{OWNER_WS}", headers=headers)
        assert r.status_code == 200, r.text
        aliases = {a["alias"] for a in r.json()}
        assert aliases == {"shown-one"}, aliases
        r = await client.get("/search", params={"keywords": "one"}, headers=headers)
        assert r.status_code == 200, r.text
        aliases = {a["alias"] for a in r.json()}
        assert "hidden-one" not in aliases and "shown-one" in aliases
    r = await client.get(f"/artifacts/{OWNER_WS}", headers=H(owner))
    assert {"hidden-one", "shown-one"} <= {a["alias"] for a in r.json()}


async def test_drafts_hidden_from_readers(client, owner):
    await _artifact(client, owner, "draft-only", permissions={"*": "r"}, commit=False)
    r = await client.get(f"/artifacts/{OWNER_WS}")
    assert "draft-only" not in {a["alias"] for a in r.json()}


async def test_children_of_private_collection_not_listable(client, owner, stranger):
    await _artifact(client, owner, "coll", type="collection", body=None)
    await _artifact(client, owner, "kid", parent_id=f"{OWNER_WS}/coll")
    r = await client.get(f"/artifacts/{OWNER_WS}/coll/children", headers=H(stranger))
    assert r.status_code == 403
    r = await client.get(f"/artifacts/{OWNER_WS}/coll/children", headers=H(owner))
    assert r.status_code == 200 and [a["alias"] for a in r.json()] == ["kid"]


async def test_list_limit_capped(client, owner):
    r = await client.get(f"/artifacts/{OWNER_WS}", params={"limit": 10 ** 9}, headers=H(owner))
    assert r.status_code == 200


# ── 3/4. No takeover via create(parent), overwrite or set_parent ──────────


async def test_cannot_create_child_in_foreign_collection(client, owner, stranger):
    await _artifact(client, owner, "c1", type="collection", body=None, permissions={"*": "r"})
    r = await client.post("/artifacts/stranger-ws", json={
        "alias": "intruder", "manifest": {"name": "x"}, "parent_id": f"{OWNER_WS}/c1"}, headers=H(stranger))
    assert r.status_code == 403, r.text


async def test_collection_can_open_submissions(client, owner, stranger):
    await _artifact(client, owner, "c2", type="collection", body=None, permissions={"@": "r+"})
    r = await client.post("/artifacts/stranger-ws", json={
        "alias": "submission", "manifest": {"name": "x"}, "parent_id": f"{OWNER_WS}/c2",
        "stage": True}, headers=H(stranger))
    assert r.status_code == 200, r.text


async def test_overwrite_requires_owner(client, owner):
    await _artifact(client, owner, "victim", permissions={"@": "rw"})
    writer = make_token("writer", "writer-ws")
    r = await client.post(f"/artifacts/{OWNER_WS}", json={
        "alias": "victim", "manifest": {"name": "pwned"}, "overwrite": True}, headers=H(writer))
    assert r.status_code == 403, r.text


async def test_set_parent_needs_edit_and_attach(client, owner, stranger):
    await _artifact(client, owner, "movable", permissions={"*": "r"})
    await _artifact(client, owner, "c3", type="collection", body=None)
    r = await client.put(f"/artifacts/{OWNER_WS}/movable/parent",
                         json={"parent_id": f"{OWNER_WS}/c3"}, headers=H(stranger))
    assert r.status_code == 403, r.text
    r = await client.put(f"/artifacts/{OWNER_WS}/movable/parent",
                         json={"parent_id": f"{OWNER_WS}/c3"}, headers=H(owner))
    assert r.status_code == 200, r.text


# ── 7. Presigned URLs ─────────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["delete_object", "put_object_acl", "list_objects_v2"])
async def test_presign_only_get_put(client, owner, method):
    await _artifact(client, owner, "ps")
    r = await client.post(f"/artifacts/{OWNER_WS}/ps/presigned-url",
                          json={"file_path": "data.txt", "method": method}, headers=H(owner))
    assert r.status_code == 400, r.text


async def test_presign_expiry_capped_and_path_checked(client, owner):
    await _artifact(client, owner, "ps2")
    r = await client.post(f"/artifacts/{OWNER_WS}/ps2/presigned-url",
                          json={"file_path": "data.txt", "expires_in": 10 ** 9}, headers=H(owner))
    assert r.status_code == 200, r.text
    assert "X-Amz-Expires=86400" in r.json()["url"]
    r = await client.post(f"/artifacts/{OWNER_WS}/ps2/presigned-url",
                          json={"file_path": "../../other-ws/x"}, headers=H(owner))
    assert r.status_code == 400


# ── 8. Path validation on every key ───────────────────────────────────────


@pytest.mark.parametrize("bad", ["../escape.txt", "a/../../b", "a//b", "a/\x00b", "/abs"])
def test_make_key_rejects_bad_paths(bad):
    from hypha_artifacts.s3 import S3Config
    s3 = S3Controller(S3Config(endpoint_url="http://x", access_key_id="a", secret_access_key="b"))
    with pytest.raises(ValueError):
        s3._make_key("ws", "id", 0, bad)


async def test_upload_rejects_traversal(client, owner):
    await _artifact(client, owner, "trav", commit=False)
    r = await client.put(f"/files/{OWNER_WS}/trav/a%2F..%2F..%2Fx?stage=true", content=b"x", headers=H(owner))
    assert r.status_code in (400, 404), r.text


# ── 10. Active content never renders on the API origin ────────────────────


@pytest.mark.parametrize("name", ["x.html", "x.svg", "x.xhtml", "x.xml", "x.js"])
async def test_active_content_forced_to_download(client, owner, name):
    await _artifact(client, owner, "xss-" + name.replace(".", "-"), permissions={"*": "r"}, body=None, commit=False)
    alias = "xss-" + name.replace(".", "-")
    r = await client.put(f"/files/{OWNER_WS}/{alias}/{name}?stage=true", content=b"<script>alert(1)</script>",
                         headers=H(owner))
    assert r.status_code == 200, r.text
    await client.post(f"/artifacts/{OWNER_WS}/{alias}/commit", json={}, headers=H(owner))
    r = await client.get(f"/files/{OWNER_WS}/{alias}/{name}", follow_redirects=True)
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]


async def test_png_stays_inline_but_sandboxed(client, owner):
    await _artifact(client, owner, "img", permissions={"*": "r"}, body=None, commit=False)
    await client.put(f"/files/{OWNER_WS}/img/a.png?stage=true", content=b"\x89PNG", headers=H(owner))
    await client.post(f"/artifacts/{OWNER_WS}/img/commit", json={}, headers=H(owner))
    r = await client.get(f"/files/{OWNER_WS}/img/a.png", follow_redirects=True)
    assert "content-disposition" not in r.headers
    assert "sandbox" in r.headers["content-security-policy"]


# ── view: permission-checked, token→cookie exchange, cookie not a bearer ──


async def test_view_on_api_host_redirects_to_content_subdomain(client, owner, monkeypatch):
    monkeypatch.setenv("CONTENT_DOMAIN_SUFFIX", ".art.test")
    r = await client.get(f"/view/{OWNER_WS}/site/index.html?x=1", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == f"https://{OWNER_WS}--site.art.test/index.html?x=1"


async def test_view_token_exchanged_for_bound_cookie(app, owner):
    import httpx
    from httpx import ASGITransport
    from hypha_artifacts.main import SubdomainRewriteMiddleware  # noqa: F401 (wired by env)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await _artifact(c, owner, "site", body=None, commit=False)
        await c.put(f"/files/{OWNER_WS}/site/index.html?stage=true", content=b"<h1>hi</h1>", headers=H(owner))
        await c.post(f"/artifacts/{OWNER_WS}/site/commit", json={}, headers=H(owner))
        await c.post(f"/artifacts/{OWNER_WS}/site/enable-view", headers=H(owner))

    # Re-create the app with a content domain so the subdomain middleware is active.
    import os
    from hypha_artifacts.main import create_app
    os.environ["CONTENT_DOMAIN_SUFFIX"] = ".art.test"
    try:
        app2 = create_app(database=app.state.database, s3_controller=app.state.s3_controller,
                          config={"manage_schema": True})
        host = f"{OWNER_WS}--site.art.test"
        async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url=f"https://{host}") as c:
            r = await c.get("/", follow_redirects=False)
            assert r.status_code == 403  # private
            r = await c.get(f"/?token={owner}&a=1", follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/?a=1"
            cookie = r.cookies.get("__Host-hart_view")
            sc = r.headers["set-cookie"].lower()
            assert cookie and "httponly" in sc and "secure" in sc and "path=/" in sc and "domain" not in sc
            r = await c.get("/", cookies={"__Host-hart_view": cookie})
            assert r.status_code == 200 and b"hi" in r.content
            # the cookie JWT is useless as a bearer token on the API
        async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://api.art") as c:
            r = await c.get(f"/artifacts/{OWNER_WS}/site", headers=H(cookie))
            assert r.status_code == 401
    finally:
        os.environ.pop("CONTENT_DOMAIN_SUFFIX", None)


async def test_query_token_not_accepted_for_writes(client, owner):
    r = await client.post(f"/artifacts/{OWNER_WS}?token={owner}", json={"alias": "q", "manifest": {"name": "q"}})
    assert r.status_code == 401


# ── Shared-DB mode / custom S3 ────────────────────────────────────────────


async def test_shared_mode_runs_no_ddl(database):
    from hypha_artifacts.database import Database
    shared = Database(database.database_url, manage_schema=False)
    await shared.init()  # verifies columns only
    await shared.close()


def test_custom_s3_resolution_and_ssrf_allowlist(controller):
    class A:
        def __init__(self, secrets):
            self.secrets, self.workspace = secrets, "bioimage-io"

    good = A({"S3_ENDPOINT_URL": "https://livingobjects.ebi.ac.uk", "S3_ACCESS_KEY_ID": "k",
              "S3_SECRET_ACCESS_KEY": "s", "S3_BUCKET": "bioimage.io", "S3_PREFIX": "bioimage-io/artifacts"})
    with pytest.raises(PermissionError):  # not allowlisted yet
        controller._s3_for(A({}), good)
    controller._custom_s3_hosts = {"livingobjects.ebi.ac.uk"}
    s3 = controller._s3_for(A({}), good)  # inherited from the parent collection
    assert s3 is not controller.s3
    assert s3._make_key("ignored", "abc", 2, "f.txt") == "bioimage-io/artifacts/abc/v2/f.txt"
    for evil in ("http://livingobjects.ebi.ac.uk", "https://redis.hypha.svc.cluster.local"):
        with pytest.raises(PermissionError):
            controller._s3_for(A({**good.secrets, "S3_ENDPOINT_URL": evil}))
    assert controller._s3_for(A({"S3_BUCKET": "x"})) is controller.s3  # no creds -> default


# ── 9. Discarding an in-place staged edit restores committed bytes (hypha #1041) ──


async def test_discard_inplace_edit_restores_committed_file(client, owner):
    await _artifact(client, owner, "inplace", body=b"original")
    # stage an in-place edit (edit_version intent) and overwrite + add files
    r = await client.put(f"/artifacts/{OWNER_WS}/inplace", json={"manifest": {"name": "e"}, "stage": True},
                         headers=H(owner))
    assert r.status_code == 200, r.text
    r = await client.put(f"/files/{OWNER_WS}/inplace/data.txt?stage=true", content=b"EDITED", headers=H(owner))
    assert r.status_code == 200, r.text
    r = await client.put(f"/files/{OWNER_WS}/inplace/new.txt?stage=true", content=b"new", headers=H(owner))
    assert r.status_code == 200, r.text
    r = await client.post(f"/artifacts/{OWNER_WS}/inplace/discard", headers=H(owner))
    assert r.status_code == 200, r.text
    r = await client.get(f"/files/{OWNER_WS}/inplace/data.txt", headers=H(owner), follow_redirects=True)
    assert r.content == b"original"
    r = await client.get(f"/files/{OWNER_WS}/inplace/new.txt", headers=H(owner), follow_redirects=True)
    assert r.status_code == 404
    # backup area is cleaned up and never visible as a file
    r = await client.get(f"/files/{OWNER_WS}/inplace", headers=H(owner))
    paths = [f["path"] for f in r.json()]
    assert paths == ["data.txt"], paths  # backup area cleaned up, never listed as a file


async def test_commit_inplace_edit_keeps_edit(client, owner):
    await _artifact(client, owner, "inplace2", body=b"original")
    await client.put(f"/artifacts/{OWNER_WS}/inplace2", json={"manifest": {"name": "e"}, "stage": True},
                     headers=H(owner))
    await client.put(f"/files/{OWNER_WS}/inplace2/data.txt?stage=true", content=b"EDITED", headers=H(owner))
    r = await client.post(f"/artifacts/{OWNER_WS}/inplace2/commit", json={}, headers=H(owner))
    assert r.status_code == 200, r.text
    r = await client.get(f"/files/{OWNER_WS}/inplace2/data.txt", headers=H(owner), follow_redirects=True)
    assert r.content == b"EDITED"


async def test_multipart_into_staged_artifact(client, owner, s3_controller):
    """Multipart upload follows staging (was: always wrote the latest committed version)."""
    await _artifact(client, owner, "mp", body=b"v0-content")
    r = await client.put(f"/artifacts/{OWNER_WS}/mp", json={"manifest": {"name": "mp"}, "stage": True},
                         headers=H(owner))
    assert r.status_code == 200, r.text
    r = await client.post(f"/artifacts/{OWNER_WS}/mp/multipart/start", json={"file_path": "big.bin"},
                          headers=H(owner))
    assert r.status_code == 200, r.text
    upload_id = r.json()["upload_id"]
    r = await client.post(f"/artifacts/{OWNER_WS}/mp/multipart/url", json={
        "file_path": "big.bin", "upload_id": upload_id, "part_number": 1}, headers=H(owner))
    assert r.status_code == 200, r.text
    import httpx
    async with httpx.AsyncClient() as raw:
        put = await raw.put(r.json()["url"], content=b"x" * 1024)
    assert put.status_code == 200, put.text
    r = await client.post(f"/artifacts/{OWNER_WS}/mp/multipart/complete", json={
        "file_path": "big.bin", "upload_id": upload_id,
        "parts": [{"part_number": 1, "etag": put.headers["etag"]}]}, headers=H(owner))
    assert r.status_code == 200, r.text
    r = await client.post(f"/artifacts/{OWNER_WS}/mp/commit", json={}, headers=H(owner))
    assert r.status_code == 200, r.text
    r = await client.get(f"/files/{OWNER_WS}/mp/big.bin", headers=H(owner), follow_redirects=True)
    assert r.status_code == 200 and len(r.content) == 1024
    # v0 untouched
    r = await client.get(f"/files/{OWNER_WS}/mp/data.txt?version=v0", headers=H(owner), follow_redirects=True)
    assert r.content == b"v0-content"


async def test_storage_secrets_operator_only(client, owner, admin_token):
    await _artifact(client, owner, "s3guard", body=None, commit=False)
    for body in ({"S3_PREFIX": "other-ws/artifacts"}, {"s3_bucket": "x"}):
        r = await client.put(f"/artifacts/{OWNER_WS}/s3guard/secrets", json=body, headers=H(owner))
        assert r.status_code == 403, r.text
    r = await client.post(f"/artifacts/{OWNER_WS}", json={"alias": "s3g2", "manifest": {"name": "x"},
                                                          "secrets": {"S3_BUCKET": "x"}}, headers=H(owner))
    assert r.status_code == 403
    r = await client.put(f"/artifacts/{OWNER_WS}/s3guard/secrets", json={"API_KEY": "ok"}, headers=H(owner))
    assert r.status_code == 200
    r = await client.put(f"/artifacts/{OWNER_WS}/s3guard/secrets", json={"S3_REGION_NAME": "eu"},
                         headers=H(admin_token))
    assert r.status_code == 200


async def test_zip_content_length_is_exact(client, owner):
    """uvicorn aborts a response whose body != Content-Length (httpx ASGI transport does not
    enforce it, so compare explicitly)."""
    await _artifact(client, owner, "zipsize", body=None, commit=False)
    for name, n in (("data/small.bin", 262144), ("a.txt", 10), ("ünï/cødé.txt", 3)):
        await client.put(f"/files/{OWNER_WS}/zipsize/{name}?stage=true", content=b"x" * n, headers=H(owner))
    await client.post(f"/artifacts/{OWNER_WS}/zipsize/commit", json={}, headers=H(owner))
    for params in ({}, {"file": "data/small.bin"}):
        r = await client.get(f"/artifacts/{OWNER_WS}/zipsize/zip", params=params, headers=H(owner))
        assert r.status_code == 200
        assert int(r.headers["content-length"]) == len(r.content), params
        import io, zipfile
        assert zipfile.ZipFile(io.BytesIO(r.content)).testzip() is None


async def test_anonymous_metadata_read_follows_permissions(client, owner):
    await _artifact(client, owner, "pub-meta", permissions={"*": "r"})
    await _artifact(client, owner, "priv-meta")
    r = await client.get(f"/artifacts/{OWNER_WS}/pub-meta")
    assert r.status_code == 200 and r.json()["alias"] == "pub-meta"
    assert "secrets" not in r.json()
    r = await client.get(f"/artifacts/{OWNER_WS}/priv-meta")
    assert r.status_code == 403
    # staged drafts are editor-only
    await client.put(f"/artifacts/{OWNER_WS}/pub-meta", json={"manifest": {"name": "draft!"}, "stage": True},
                     headers=H(owner))
    r = await client.get(f"/artifacts/{OWNER_WS}/pub-meta", params={"stage": "true"})
    assert r.status_code == 403
    r = await client.get(f"/artifacts/{OWNER_WS}/pub-meta", params={"stage": "true"}, headers=H(owner))
    assert r.status_code == 200 and r.json()["manifest"]["name"] == "draft!"


async def test_operator_minted_user_token_is_not_admin(client, admin_token):
    r = await client.post("/auth/token", json={"user_id": "u-x", "workspace": "lab-x", "permission": "rw"},
                          headers=H(admin_token))
    tok = r.json()["token"]
    who = (await client.get("/auth/whoami", headers=H(tok))).json()
    assert "admin" not in who["roles"] and who["workspaces"] == {"lab-x": "rw"}, who
    # it is a delegated token: it cannot mint (and so cannot renew/re-scope) further tokens
    r = await client.post("/auth/token", json={"workspace": "lab-x", "permission": "r"}, headers=H(tok))
    assert r.status_code == 403, r.text


async def test_site_id_host_for_long_workspace_names(app, monkeypatch):
    """ws-user-u-<32hex> workspaces can't fit <ws>--<alias> in a 63-char DNS label: /view
    redirects to a-<id>, which serves (permission-checked) and does the cookie exchange."""
    import httpx
    from httpx import ASGITransport
    from hypha_artifacts.main import create_app
    long_ws = "ws-user-u-" + "c" * 32
    owner = make_token("siteowner", long_ws)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post(f"/artifacts/{long_ws}", json={"alias": "quarterly-imaging-report", "manifest": {"n": 1}, "stage": True},
                         headers=H(owner))
        art_id = r.json()["_id"]
        await c.put(f"/files/{long_ws}/quarterly-imaging-report/index.html?stage=true", content=b"<h1>long-ws-site</h1>", headers=H(owner))
        await c.post(f"/artifacts/{long_ws}/quarterly-imaging-report/commit", json={}, headers=H(owner))
        await c.post(f"/artifacts/{long_ws}/quarterly-imaging-report/enable-view", headers=H(owner))
    monkeypatch.setenv("CONTENT_DOMAIN_SUFFIX", ".art.test")
    app2 = create_app(database=app.state.database, s3_controller=app.state.s3_controller, config={"manage_schema": True})
    label = "a-" + art_id.replace("-", "")
    assert len(label) <= 63
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="https://api.art.test") as c:
        r = await c.get(f"/view/{long_ws}/quarterly-imaging-report/index.html", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == f"https://{label}.art.test/index.html"
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url=f"https://{label}.art.test") as c:
        assert (await c.get("/")).status_code == 403  # private
        r = await c.get(f"/?token={owner}", follow_redirects=False)
        assert r.status_code == 303
        cookie = r.cookies.get("__Host-hart_view")
        r = await c.get("/", cookies={"__Host-hart_view": cookie})
        assert r.status_code == 200 and b"long-ws-site" in r.content
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url=f"https://a-{'0' * 32}.art.test") as c:
        assert (await c.get("/")).status_code == 404
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as c:
        # the internal _id route is only reachable through the site host
        monkeypatch.delenv("CONTENT_DOMAIN_SUFFIX")
        assert (await c.get(f"/view/_id/{art_id}/")).status_code in (403, 404)
