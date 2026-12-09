"""Coverage for staged edits, secrets hygiene, create validation, list filters/ordering/paging,
set_parent, zip download weights, error handlers, auth edge cases and view options."""

import base64
import io
import json
import time
import zipfile

import httpx
import pytest

from tests.conftest import make_token, make_user

H = {"Authorization": "Bearer test-admin-token"}


def bearer(tok):
    return {"Authorization": f"Bearer {tok}"}


async def _create(client, ws, alias, headers=H, **body):
    body.setdefault("manifest", {"name": alias})
    r = await client.post(f"/artifacts/{ws}", json={"alias": alias, **body}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _with_files(client, ws, alias, files: dict, headers=H, **body):
    """Create a staged artifact, upload files, commit -> committed v0 with files."""
    await _create(client, ws, alias, headers=headers, stage=True, **body)
    for p, data in files.items():
        r = await client.put(f"/files/{ws}/{alias}/{p}", content=data, params={"stage": "true"},
                             headers=headers)
        assert r.status_code == 200, r.text
    r = await client.post(f"/artifacts/{ws}/{alias}/commit", json={}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _read(client, ws, alias, headers=H, **params):
    r = await client.get(f"/artifacts/{ws}/{alias}", params={"silent": "true", **params}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _aliases(client, ws, headers=H, **params):
    if "filters" in params and not isinstance(params["filters"], str):
        params["filters"] = json.dumps(params["filters"])
    r = await client.get(f"/artifacts/{ws}", params=params, headers=headers)
    assert r.status_code == 200, r.text
    return [a["alias"] for a in r.json()]


# ── Staged edit → commit ─────────────────────────────────────────────────

async def test_staged_edit_applies_only_on_commit(client):
    ws = "ed-ws"
    await _create(client, ws, "e1", manifest={"name": "old"}, config={"foo": "old", "keep": 1},
                  secrets={"K": "old-secret"}, type="generic")
    r = await client.put(f"/artifacts/{ws}/e1", json={
        "manifest": {"name": "new"}, "config": {"foo": "new"},
        "secrets": {"K": "new-secret", "K2": "added"}, "type": "model", "stage": True,
    }, headers=H)
    assert r.status_code == 200, r.text
    assert "new-secret" not in r.text and "old-secret" not in r.text

    before = await _read(client, ws, "e1")
    assert before["manifest"] == {"name": "old"}
    assert before["config"]["foo"] == "old" and before["type"] == "generic"
    assert before["staging"] == [{"_intent": "edit_version"}]
    staged = await _read(client, ws, "e1", stage="true")
    assert staged["manifest"] == {"name": "new"}
    sec = (await client.get(f"/artifacts/{ws}/e1/secrets", headers=H)).json()
    assert sec == {"K": "old-secret"}

    r = await client.post(f"/artifacts/{ws}/e1/commit", json={"comment": "apply"}, headers=H)
    assert r.status_code == 200, r.text
    after = await _read(client, ws, "e1")
    assert after["manifest"] == {"name": "new"} and after["type"] == "model"
    assert after["config"]["foo"] == "new" and after["config"]["keep"] == 1
    assert after["staging"] is None
    assert [v["version"] for v in after["versions"]] == ["v0"]  # edit, not a new version
    assert after["versions"][0]["comment"] == "apply"
    sec = (await client.get(f"/artifacts/{ws}/e1/secrets", headers=H)).json()
    assert sec == {"K": "new-secret", "K2": "added"}
    sec = (await client.get(f"/artifacts/{ws}/e1/secrets", params={"keys": "K2,nope"}, headers=H)).json()
    assert sec == {"K2": "added"}
    r = await client.post(f"/artifacts/{ws}/e1/commit", json={}, headers=H)
    assert r.status_code == 400 and "No staged changes" in r.text


async def test_staged_edit_protected_config_needs_owner(client):
    ws = "ed2-ws"
    await _create(client, ws, "p1")
    rw = bearer(make_token("rw-user", ws))
    r = await client.put(f"/artifacts/{ws}/p1", json={"config": {"permissions": {"*": "*"}},
                                                       "stage": True}, headers=rw)
    assert r.status_code == 403
    r = await client.put(f"/artifacts/{ws}/p1", json={"config": {"note": "ok"}, "stage": True}, headers=rw)
    assert r.status_code == 200
    r = await client.put(f"/artifacts/{ws}/p1", json={"secrets": {"S3_BUCKET": "x"}}, headers=rw)
    assert r.status_code == 403
    r = await client.put(f"/artifacts/{ws}/p1/secrets", json={"S3_PREFIX": "x"}, headers=rw)
    assert r.status_code == 403


async def test_secrets_never_leak(client):
    ws = "sec-ws"
    await _create(client, ws, "coll", type="collection")
    await _create(client, ws, "kid", parent_id=f"{ws}/coll", secrets={"TOKEN": "leak-me-111"})
    await _create(client, ws, "top", secrets={"TOKEN": "leak-me-222"}, manifest={"name": "searchable"})
    await _create(client, ws, "draft", stage=True, secrets={"TOKEN": "leak-me-333"})
    await client.put(f"/artifacts/{ws}/top", json={"secrets": {"T2": "leak-me-444"}, "stage": True}, headers=H)

    responses = [
        await client.get(f"/artifacts/{ws}/kid", headers=H),
        await client.get(f"/artifacts/{ws}/top", headers=H),
        await client.get(f"/artifacts/{ws}/top", params={"stage": "true"}, headers=H),
        await client.get(f"/artifacts/{ws}/draft", params={"stage": "true"}, headers=H),
        await client.get(f"/artifacts/{ws}", headers=H),
        await client.get(f"/artifacts/{ws}", params={"stage": "true"}, headers=H),
        await client.get(f"/artifacts/{ws}/coll/children", headers=H),
        await client.get("/search", params={"keywords": "searchable"}, headers=H),
        await client.post("/search", json={"filters": {"workspace": ws}}, headers=H),
    ]
    for r in responses:
        assert r.status_code == 200, r.text
        assert "leak-me" not in r.text, r.request.url
        assert '"secrets"' not in r.text
    # sanity: the search actually returned the artifact
    assert [a["alias"] for a in responses[7].json()] == ["top"]
    assert (await client.get(f"/artifacts/{ws}/top/secrets", headers=H)).json() == {"TOKEN": "leak-me-222"}
    # non-owner cannot read secrets
    r = await client.get(f"/artifacts/{ws}/top/secrets", headers=bearer(make_token("reader", ws)))
    assert r.status_code == 403


# ── Create validation ────────────────────────────────────────────────────

@pytest.mark.parametrize("alias,msg", [
    ("a" * 65, "too long"),
    (".hidden", "must not start with '.'"),
    ("a--b", "--"),
    ("-", "reserved"),
    ("~", "reserved"),
    ("has space", "may only contain"),
    ("sl/ash", "may only contain"),
])
async def test_create_alias_validation(client, alias, msg):
    r = await client.post("/artifacts/val-ws", json={"alias": alias, "manifest": {"name": "x"}}, headers=H)
    assert r.status_code == 400, r.text
    assert msg in r.json()["detail"]


async def test_create_validation_misc(client):
    ok = await _create(client, "val-ws", "a" * 64)
    assert ok["alias"] == "a" * 64
    ok = await _create(client, "val-ws", "a.b_c-1")
    assert ok["id"] == "val-ws/a.b_c-1"
    r = await client.post("/artifacts/bad--ws", json={"alias": "x", "manifest": {"name": "x"}}, headers=H)
    assert r.status_code == 400 and "Workspace must not contain '--'" in r.text
    r = await client.post("/artifacts/val-ws", json={"alias": "nomani"}, headers=H)
    assert r.status_code == 400 and "Manifest" in r.text
    r = await client.post("/artifacts/val-ws", json={"alias": "a.b_c-1", "manifest": {"name": "x"}}, headers=H)
    assert r.status_code == 409
    gen = await _create(client, "val-ws", None)
    assert gen["alias"].startswith("artifact-")
    r = await client.post("/artifacts/val-ws", json={"alias": "x", "manifest": {"name": "x"}},
                          headers=bearer(make_token("u", "other-ws")))
    assert r.status_code == 403


# ── List filters / ordering ──────────────────────────────────────────────

async def _filter_fixture(client):
    ws = "flt-ws"
    u1 = bearer(make_token("u1", ws))
    await _with_files(client, ws, "a1", {"f.txt": b"1"}, type="model",
                      manifest={"name": "alpha", "tags": ["x", "y"], "lic": "MIT"})
    await _with_files(client, ws, "a2", {"f.txt": b"2"}, headers=u1, type="dataset",
                      manifest={"name": "beta", "tags": ["y"], "lic": "Apache"})
    await _with_files(client, ws, "a3", {"f.txt": b"3"}, headers=u1, type="model",
                      manifest={"name": "alphabet", "tags": ["z"], "lic": "GPL"})
    for alias, n in (("a1", 3), ("a2", 1)):
        for _ in range(n):
            r = await client.get(f"/files/{ws}/{alias}/f.txt", headers=H)
            assert r.status_code == 200
    # silent downloads do not count
    await client.get(f"/files/{ws}/a3/f.txt", params={"silent": "true"}, headers=H)
    for alias, n in (("a3", 2), ("a2", 1)):
        for _ in range(n):
            await client.get(f"/artifacts/{ws}/{alias}", headers=H)
    return ws


async def test_list_filters_exact_sets(client):
    ws = await _filter_fixture(client)
    S = lambda **p: _aliases(client, ws, **p)  # noqa: E731
    assert sorted(await S()) == ["a1", "a2", "a3"]
    assert sorted(await S(filters={"type": "model"})) == ["a1", "a3"]
    assert sorted(await S(filters={"created_by": "u1"})) == ["a2", "a3"]
    assert sorted(await S(filters={"created_by": "u1", "type": "model"})) == ["a3"]
    assert await S(filters={"manifest": {"name": "alpha"}}) == ["a1"]
    assert sorted(await S(filters={"manifest": {"name": "alpha*"}})) == ["a1", "a3"]
    assert sorted(await S(filters={"manifest": {"name": {"$like": "*BET*"}}})) == ["a2", "a3"]
    assert sorted(await S(filters={"manifest": {"lic": {"$in": ["MIT", "GPL"]}}})) == ["a1", "a3"]
    assert sorted(await S(filters={"manifest": {"tags": {"$all": ["y"]}}})) == ["a1", "a2"]
    assert await S(filters={"manifest": {"tags": ["x", "y"]}}) == ["a1"]
    assert sorted(await S(filters={"manifest": {"$or": [{"name": "beta"}, {"lic": "GPL"}]}})) == ["a2", "a3"]
    assert await S(filters={"manifest": {"$and": [{"name": "alpha*"}, {"lic": "GPL"}]}}) == ["a3"]
    assert sorted(await S(filters={"download_count": {"$gte": 1}})) == ["a1", "a2"]
    assert await S(filters={"download_count": {"$gt": 1, "$lte": 3}}) == ["a1"]
    assert await S(filters={"download_count": {"$lt": 1}}) == ["a3"]
    assert await S(filters={"download_count": [1, 2]}) == ["a2"]
    assert await S(filters={"download_count": 0}) == ["a3"]
    assert sorted(await S(filters={"view_count": {"$gte": 1}})) == ["a2", "a3"]
    assert await S(order_by="download_count") == ["a1", "a2", "a3"]
    assert await S(order_by="view_count") == ["a3", "a2", "a1"]
    assert sorted(await S(keywords="alpha")) == ["a1", "a3"]
    assert await S(keywords="alpha,bet") == ["a3"]

    # POST /search with the same filter grammar (cross-workspace)
    r = await client.post("/search", json={"filters": {"workspace": ws, "type": "model"},
                                           "order_by": "download_count"}, headers=H)
    assert [a["alias"] for a in r.json()] == ["a1", "a3"]
    r = await client.get("/search", params={"type": "dataset", "workspace": ws}, headers=H)
    assert [a["alias"] for a in r.json()] == ["a2"]


@pytest.mark.parametrize("filters", [
    {"download_count": {"$gt": "x"}},
    {"download_count": True},
    {"type": 5},
    {"manifest": {"bad key;": "x"}},
    {"manifest": {"k": {"$in": "notalist"}}},
    {"manifest": {"$or": "nope"}},
    [1, 2],
    "not json",
])
async def test_list_filters_rejected(client, filters):
    raw = filters if isinstance(filters, str) else json.dumps(filters)
    r = await client.get("/artifacts/flt-ws", params={"filters": raw}, headers=H)
    assert r.status_code == 400, r.text


async def test_children_paging_25(client):
    ws = "pg-ws"
    await _create(client, ws, "coll", type="collection")
    for i in range(25):
        await _create(client, ws, f"c{i:02d}", parent_id=f"{ws}/coll")
    coll = await _read(client, ws, "coll")
    assert coll["child_count"] == 25 and coll["config"]["is_collection"] is True
    pages = []
    for off in range(0, 25, 7):
        r = await client.get(f"/artifacts/{ws}/coll/children", params={"offset": off, "limit": 7}, headers=H)
        pages.append([a["alias"] for a in r.json()])
    assert [len(p) for p in pages] == [7, 7, 7, 4]
    flat = [a for p in pages for a in p]
    assert sorted(flat) == [f"c{i:02d}" for i in range(25)], "paging dropped/duplicated children"
    # list via parent_id is the same set, children never leak into the top-level listing
    allk = await _aliases(client, ws, parent_id=f"{ws}/coll", limit=100)
    assert sorted(allk) == sorted(flat)
    assert await _aliases(client, ws) == ["coll"]
    r = await client.get(f"/artifacts/{ws}/ghost/children", headers=H)
    assert r.status_code == 200 and r.json() == []


# ── set_parent ───────────────────────────────────────────────────────────

async def test_set_parent_rules(client):
    await _create(client, "pa-ws", "coll", type="collection",
                  config={"permissions": {"guest": "rw"}})
    await _create(client, "pa-ws", "coll2")
    await _create(client, "pb-ws", "other", type="collection")
    await _create(client, "pa-ws", "kid", parent_id="pa-ws/coll")

    r = await client.put("/artifacts/pa-ws/kid/parent", json={"parent_id": "pb-ws/other"}, headers=H)
    assert r.status_code == 400 and "different workspace" in r.text
    r = await client.put("/artifacts/pa-ws/kid/parent", json={"parent_id": "pa-ws/kid"}, headers=H)
    assert r.status_code == 400 and "own parent" in r.text
    r = await client.put("/artifacts/pa-ws/coll/parent", json={"parent_id": "pa-ws/kid"}, headers=H)
    assert r.status_code == 400 and "circular" in r.text
    r = await client.put("/artifacts/pa-ws/kid/parent", json={"parent_id": "pa-ws/ghost"}, headers=H)
    assert r.status_code == 404

    r = await client.put("/artifacts/pa-ws/kid/parent", json={"parent_id": "pa-ws/coll2"}, headers=H)
    assert r.status_code == 200 and r.json()["parent_id"] == "pa-ws/coll2"
    assert (await _read(client, "pa-ws", "coll2"))["config"]["is_collection"] is True
    r = await client.put("/artifacts/pa-ws/kid/parent", json={"parent_id": "pa-ws/coll"}, headers=H)
    assert r.json()["parent_id"] == "pa-ws/coll"

    # guest has rw on the collection (so edit on kid) but no workspace rw → cannot orphan
    guest = bearer(make_token("guest", "guest-ws"))
    r = await client.put("/artifacts/pa-ws/kid/parent", json={"parent_id": None}, headers=guest)
    assert r.status_code == 403 and "orphan" in r.text
    r = await client.put("/artifacts/pa-ws/kid/parent", json={"parent_id": None}, headers=H)
    assert r.status_code == 200 and r.json().get("parent_id") is None
    assert "kid" in await _aliases(client, "pa-ws")


# ── Zip + download weights ───────────────────────────────────────────────

async def _dl(client, ws, alias):
    return (await _read(client, ws, alias))["download_count"]


async def test_zip_download_weights_and_silent(client):
    ws = "zip-ws"
    await _with_files(client, ws, "z", {"a.txt": b"AAA", "dir/b.txt": b"BB", "c.txt": b"C"},
                      config={"download_weights": {"a.txt": 2, "dir/b.txt": 3}})
    r = await client.get(f"/artifacts/{ws}/z/zip", headers=H)
    assert r.status_code == 200
    assert int(r.headers["content-length"]) == len(r.content)
    assert r.headers["content-disposition"] == "attachment; filename=z.zip"
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert {n: zf.read(n) for n in zf.namelist()} == {"a.txt": b"AAA", "dir/b.txt": b"BB", "c.txt": b"C"}
    assert await _dl(client, ws, "z") == 5

    r = await client.get(f"/artifacts/{ws}/z/zip", params=[("file", "a.txt"), ("file", "c.txt")], headers=H)
    assert sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == ["a.txt", "c.txt"]
    assert await _dl(client, ws, "z") == 7

    r = await client.get(f"/artifacts/{ws}/z/zip", params={"silent": "true"}, headers=H)
    assert r.status_code == 200
    assert await _dl(client, ws, "z") == 7

    r = await client.get(f"/artifacts/{ws}/z/zip", params={"file": "nope.txt"}, headers=H)
    assert r.status_code == 404
    r = await client.get(f"/artifacts/{ws}/z/zip", params={"version": "v9"}, headers=H)
    assert r.status_code == 400


async def test_zip_special_create_zip_weight(client):
    ws = "zip2-ws"
    await _with_files(client, ws, "z", {"a.txt": b"A", "b.txt": b"B"},
                      config={"download_weights": {"a.txt": 2, "create-zip-file": 7}})
    await client.get(f"/artifacts/{ws}/z/zip", headers=H)
    assert await _dl(client, ws, "z") == 7
    await client.get(f"/artifacts/{ws}/z/zip", params={"file": "a.txt"}, headers=H)
    assert await _dl(client, ws, "z") == 14
    await client.get(f"/artifacts/{ws}/z/zip", params={"file": "a.txt", "silent": "true"}, headers=H)
    assert await _dl(client, ws, "z") == 14
    # file download uses its own weight, not the zip weight
    await client.get(f"/files/{ws}/z/a.txt", headers=H)
    assert await _dl(client, ws, "z") == 16
    await client.get(f"/files/{ws}/z/b.txt", headers=H)  # weights configured, b has none → 0
    assert await _dl(client, ws, "z") == 16
    # private artifact: anonymous zip refused
    r = await client.get(f"/artifacts/{ws}/z/zip")
    assert r.status_code == 403


async def test_reset_stats_route(client):
    ws = "rs-ws"
    await _create(client, ws, "r")
    r = await client.post(f"/artifacts/{ws}/r/reset-stats", json={}, headers=H)
    assert r.status_code == 200, r.text
    assert (await client.get(f"/artifacts/{ws}/r", headers=H)).json()["download_count"] == 0
    r = await client.post(f"/artifacts/{ws}/r/reset-stats", json={})
    assert r.status_code == 401


# ── Error handlers ───────────────────────────────────────────────────────

def _raw_client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                             base_url="http://test")


async def test_global_500_does_not_leak(app, client, s3_controller, monkeypatch):
    await _with_files(client, "err-ws", "e", {"f.txt": b"x"})

    async def boom(*a, **k):
        raise RuntimeError("secret-host-xyz:9000/bucket/key")
    monkeypatch.setattr(s3_controller, "get_file", boom)
    async with _raw_client(app) as c:
        r = await c.get("/files/err-ws/e/f.txt", headers=H)
    assert r.status_code == 500
    body = r.json()
    assert body["error"] == "Internal server error"
    assert len(body["error_id"]) == 12
    assert "secret-host-xyz" not in r.text


@pytest.mark.parametrize("code,status,detail", [
    ("NoSuchKey", 404, "Not found in storage"),
    ("NotFound", 404, "Not found in storage"),
    ("InvalidRange", 400, "Invalid request: InvalidRange"),
    ("SlowDown", 503, "Storage busy, retry shortly"),
    ("AccessDenied", 502, "Storage error"),
])
async def test_storage_errors_mapped(app, client, s3_controller, monkeypatch, code, status, detail):
    from botocore.exceptions import ClientError
    await _with_files(client, "err-ws", "e", {"f.txt": b"x"})

    async def boom(*a, **k):
        raise ClientError({"Error": {"Code": code, "Message": "bucket=secret-bkt key=k"}}, "GetObject")
    monkeypatch.setattr(s3_controller, "get_file", boom)
    async with _raw_client(app) as c:
        r = await c.get("/files/err-ws/e/f.txt", headers=H)
    assert r.status_code == status
    assert r.json() == {"detail": detail}
    assert "secret-bkt" not in r.text
    if status == 503:
        assert r.headers["retry-after"] == "5"


async def test_typed_handlers_for_uncaught_valueerror_keyerror(app, client, s3_controller, monkeypatch):
    await _with_files(client, "err-ws", "e", {"f.txt": b"x"})
    for exc, status in ((ValueError("bad thing"), 400), (KeyError("gone"), 404),
                        (PermissionError("nope"), 403)):
        async def boom(*a, _e=exc, **k):
            raise _e
        monkeypatch.setattr(s3_controller, "get_file", boom)
        async with _raw_client(app) as c:
            r = await c.get("/files/err-ws/e/f.txt", headers=H)
        assert r.status_code == status, (exc, r.text)


# ── Auth edge cases ──────────────────────────────────────────────────────

def _jwt(payload, alg="HS256", secret=None):
    from jose import jwt
    import hypha_artifacts.auth as auth_mod
    return jwt.encode(payload, secret or auth_mod.JWT_SECRET, algorithm=alg)


def _claims(**over):
    now = int(time.time())
    base = {"iss": "hypha-artifacts", "aud": "hypha-artifacts", "sub": "mallory",
            "iat": now, "exp": now + 600, "scope": "", "roles": ["admin"]}
    base.update(over)
    return base


async def test_auth_edge_cases(client):
    from hypha_artifacts.auth import generate_token
    ok = make_token("alice", "alice-ws")
    r = await client.get("/auth/whoami", headers=bearer(ok))
    assert r.status_code == 200 and r.json()["user_id"] == "alice"
    assert r.json()["workspaces"]["alice-ws"] == "rw"

    expired = generate_token(make_user("alice", "alice-ws"), expires_in=-10)
    unsigned = (base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').decode().rstrip("=") + "." +
                base64.urlsafe_b64encode(json.dumps(_claims()).encode()).decode().rstrip("=") + ".")
    cases = {
        "no header": {},
        "empty": {"Authorization": ""},
        "bearer only": {"Authorization": "Bearer "},
        "garbage": bearer("not-a-jwt"),
        "expired": bearer(expired),
        "wrong aud": bearer(_jwt(_claims(aud="someone-else"))),
        "wrong iss": bearer(_jwt(_claims(iss="evil"))),
        "wrong secret": bearer(_jwt(_claims(), secret="x" * 40)),
        "alg none": bearer(unsigned),
        "view cookie as bearer": bearer(generate_token(make_user("alice", "alice-ws"), view="a/b")),
    }
    for name, hdr in cases.items():
        r = await client.get("/auth/whoami", headers=hdr)
        assert r.status_code == 401, (name, r.status_code, r.text)
    r = await client.get("/auth/whoami", headers=bearer(expired))
    assert r.json()["detail"] == "Token expired"

    # optional-auth routes: a BAD token is a 401, not a silent anonymous downgrade
    await _create(client, "pub-ws", "p", config={"permissions": {"*": "r"}})
    assert (await client.get("/artifacts/pub-ws/p")).status_code == 200
    for name in ("expired", "wrong aud", "alg none"):
        r = await client.get("/artifacts/pub-ws/p", headers=cases[name])
        assert r.status_code == 401, name
    # ?token= accepted on GET, never on writes
    assert (await client.get("/auth/whoami", params={"token": ok})).status_code == 200
    r = await client.post("/artifacts/alice-ws", params={"token": ok},
                          json={"alias": "q", "manifest": {"name": "q"}})
    assert r.status_code == 401


# ── View options ─────────────────────────────────────────────────────────

async def _site(client, ws, alias, html=b"<html><head><title>t</title></head><body>hi</body></html>"):
    await _with_files(client, ws, alias, {"index.html": html, "sub/page.html": html, "app.js": b"1"},
                      config={"permissions": {"*": "r"}})


async def test_view_inject_script_and_code(client):
    ws = "vw-ws"
    await _site(client, ws, "bad")
    r = await client.post(f"/artifacts/{ws}/bad/enable-view",
                          json={"inject_script": "javascript:alert(1)"}, headers=H)
    assert r.status_code == 200 and r.json()["view_config"]["inject_script"] == "javascript:alert(1)"
    r = await client.get(f"/view/{ws}/bad/")
    assert r.status_code == 200 and b"<body>hi" in r.content
    assert b"javascript:" not in r.content and b"<script" not in r.content

    await _site(client, ws, "quote")
    await client.post(f"/artifacts/{ws}/quote/enable-view",
                      json={"inject_script": 'https://x.example/a.js"><script>alert(1)</script>'}, headers=H)
    r = await client.get(f"/view/{ws}/quote/")
    assert b"<script" not in r.content

    await _site(client, ws, "good")
    await client.post(f"/artifacts/{ws}/good/enable-view",
                      json={"inject_script": "https://cdn.example/bridge.js?a=1&b=2"}, headers=H)
    r = await client.get(f"/view/{ws}/good/")
    assert b'<script src="https://cdn.example/bridge.js?a=1&amp;b=2"></script>' in r.content
    r = await client.get(f"/view/{ws}/good/app.js")  # non-HTML untouched
    assert r.content == b"1"

    await _site(client, ws, "code")
    await client.post(f"/artifacts/{ws}/code/enable-view",
                      json={"inject_code": "window.X=1", "inject_script": "https://cdn.example/b.js"},
                      headers=H)
    r = await client.get(f"/view/{ws}/code/sub/page.html")
    assert b"<script data-remix-bridge>window.X=1</script>" in r.content
    assert b"cdn.example" not in r.content


async def test_view_root_directory_content_base_url_and_disable(client):
    ws = "vw2-ws"
    await _with_files(client, ws, "s", {"dist/index.html": b"<p>dist</p>", "index.html": b"<p>root</p>"},
                      config={"permissions": {"*": "r"}})
    r = await client.get(f"/view/{ws}/s/")
    assert r.status_code == 404 and "View not enabled" in r.text
    await client.post(f"/artifacts/{ws}/s/enable-view", json={"root_directory": "/dist/"}, headers=H)
    r = await client.get(f"/view/{ws}/s")
    assert r.status_code == 200 and r.content == b"<p>dist</p>"
    r = await client.get(f"/view/{ws}/s/missing.html")
    assert r.status_code == 404

    r = await client.post(f"/artifacts/{ws}/s/enable-view",
                          json={"content_base_url": "https://site.example/", "headers": {"X-A": "1"}},
                          headers=H)
    assert r.json()["view_config"] == {"enabled": True, "headers": {"X-A": "1"},
                                       "content_base_url": "https://site.example/"}
    r = await client.get(f"/view/{ws}/s/")
    assert r.status_code == 403 and "Host mismatch" in r.text
    r = await client.get(f"/view/{ws}/s/", headers={"host": "site.example"})
    assert r.status_code == 200 and r.content == b"<p>root</p>"

    # only an editor may enable/disable
    rd = bearer(make_token("reader", "elsewhere"))
    assert (await client.post(f"/artifacts/{ws}/s/enable-view", headers=rd)).status_code == 403
    assert (await client.post(f"/artifacts/{ws}/s/disable-view", headers=rd)).status_code == 403
    assert (await client.post(f"/artifacts/{ws}/ghost/enable-view", headers=H)).status_code == 404
    r = await client.post(f"/artifacts/{ws}/s/disable-view", headers=H)
    assert r.json() == {"status": "disabled"}
    assert (await client.get(f"/view/{ws}/s/", headers={"host": "site.example"})).status_code == 404


@pytest.mark.parametrize("path", [
    "/view/ws|x/site/",
    "/view/UPPER/site/",
    "/view/a--b/site/",
    "/view/ws/a--b/",
    "/view/" + "w" * 40 + "/" + "a" * 40 + "/",
])
async def test_view_content_domain_label_validation(client, monkeypatch, path):
    """Names that can't be a DNS label fall back to the a-<id> host; unknown ones are 404."""
    monkeypatch.setenv("CONTENT_DOMAIN_SUFFIX", ".art.test")
    r = await client.get(path, follow_redirects=False)
    assert r.status_code == 404, (path, r.status_code, r.headers.get("location"))
    assert "not found" in r.text.lower()


async def test_view_non_dns_workspace_uses_id_host(client, monkeypatch, admin_token):
    """Real hypha workspaces like ws-user-github|478667 can host sites via a-<id>."""
    ws = "ws-user-github|478667"
    r = await client.post(f"/artifacts/{ws}", json={"alias": "site", "manifest": {"n": 1}},
                          headers={"Authorization": f"Bearer {admin_token}"})
    assert r.status_code == 200, r.text
    art_id = r.json()["_id"]
    monkeypatch.setenv("CONTENT_DOMAIN_SUFFIX", ".art.test")
    r = await client.get(f"/view/{ws}/site/index.html", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == f"https://a-{art_id.replace('-', '')}.art.test/index.html"


async def test_view_content_domain_redirect(client, monkeypatch):
    monkeypatch.setenv("CONTENT_DOMAIN_SUFFIX", ".art.test")
    r = await client.get("/view/my-ws/site", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "https://my-ws--site.art.test/"
    r = await client.get("/view/my-ws/site/a/b.html", params={"x": "1"}, follow_redirects=False)
    assert r.headers["location"] == "https://my-ws--site.art.test/a/b.html?x=1"


async def test_subdomain_middleware_rewrites(app, client, database, s3_controller, monkeypatch):
    ws = "sd-ws"
    await _site(client, ws, "site")
    await client.post(f"/artifacts/{ws}/site/enable-view", headers=H)
    monkeypatch.setenv("CONTENT_DOMAIN_SUFFIX", ".art.test")
    from hypha_artifacts.main import create_app
    app2 = create_app(database=database, s3_controller=s3_controller, config={"manage_schema": True})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2),
                                 base_url=f"https://{ws}--site.art.test") as c:
        r = await c.get("/")
        assert r.status_code == 200 and b"<body>hi" in r.content
        r = await c.get("/sub/page.html")
        assert r.status_code == 200 and b"<body>hi" in r.content
        r = await c.get("/", params={"token": "garbage"}, follow_redirects=False)
        assert r.status_code == 401
    # host without "--" is not rewritten → normal API routing
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2),
                                 base_url="https://plain.art.test") as c:
        assert (await c.get("/health")).json()["status"] == "ok"


async def test_readiness_checks_db_and_storage(client, monkeypatch, app):
    r = await client.get("/health/ready")
    assert r.status_code == 200 and r.json() == {"ready": True, "database": "ok", "storage": "ok"}

    class Down:
        async def __aenter__(self):
            raise ConnectionError("storage down")

        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(app.state.s3_controller, "_get_client", lambda *a, **k: Down())
    r = await client.get("/health/ready")
    assert r.status_code == 503 and r.json()["storage"].startswith("fail") and r.json()["database"] == "ok"
    assert (await client.get("/health")).status_code == 200  # liveness unaffected
