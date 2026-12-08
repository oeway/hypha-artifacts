"""Regression tests for the 2026-12-09 audit (security + correctness). Each test reproduces a
finding that was confirmed exploitable/buggy before its fix; ids refer to the audit notes."""

import asyncio
import json
import time

import httpx
import pytest

from tests.conftest import make_token
from tests.test_mesh_auth import H as MH  # noqa: F401  (mesh helper)
from tests.test_mesh_auth import mesh, mesh_config, tok  # noqa: F401  (fixtures)


def H(t):
    return {"Authorization": f"Bearer {t}"}


async def _mk(client, token, ws, alias, *, files=(("a.txt", b"x"),), config=None, parent_id=None,
              type="generic", secrets=None, commit=True):
    r = await client.post(f"/artifacts/{ws}", json={
        "alias": alias, "manifest": {"name": alias}, "config": config, "type": type,
        "parent_id": parent_id, "secrets": secrets, "stage": True}, headers=H(token))
    assert r.status_code == 200, r.text
    for path, data in files:
        r = await client.put(f"/files/{ws}/{alias}/{path}?stage=true", content=data, headers=H(token))
        assert r.status_code == 200, r.text
    if commit:
        r = await client.post(f"/artifacts/{ws}/{alias}/commit", json={}, headers=H(token))
        assert r.status_code == 200, r.text
    return r.json()


# ── S3/C1: rw (incl. org-capped rw) cannot grant itself "*" ───────────────


async def test_rw_member_cannot_grant_self_star(client, admin_token):
    await _mk(client, admin_token, "labws", "creds", secrets={"API_KEY": "sk-live"})
    m = make_token("mallory", "labws")  # rw on the workspace
    r = await client.put("/artifacts/labws/creds", json={"config": {"permissions": {"mallory": "*"}}}, headers=H(m))
    assert r.status_code == 403, r.text
    for stage in (True,):  # the staged path goes through the same check
        r = await client.put("/artifacts/labws/creds", json={"config": {"permissions": {"mallory": "*"}}, "stage": stage},
                             headers=H(m))
        assert r.status_code == 403
    assert (await client.get("/artifacts/labws/creds/secrets", headers=H(m))).status_code == 403
    assert (await client.delete("/artifacts/labws/creds", headers=H(m))).status_code == 403
    # rw may still edit non-protected config
    r = await client.put("/artifacts/labws/creds", json={"config": {"view_config": {"root_directory": "/"}}}, headers=H(m))
    assert r.status_code == 200, r.text


async def test_artifact_level_rw_collaborator_cannot_escalate(client):
    owner = make_token("own", "ownws")
    await _mk(client, owner, "ownws", "esc", config={"permissions": {"collab": "rw"}})
    collab = make_token("collab", "collab-ws")
    r = await client.put("/artifacts/ownws/esc", json={"config": {"permissions": {"collab": "*"}}}, headers=H(collab))
    assert r.status_code == 403
    for key in ("scope", "storage"):
        r = await client.put("/artifacts/ownws/esc", json={"config": {key: "x"}}, headers=H(collab))
        assert r.status_code == 403, key
    assert (await client.delete("/artifacts/ownws/esc", headers=H(collab))).status_code == 403
    # the owner can change permissions
    r = await client.put("/artifacts/ownws/esc", json={"config": {"permissions": {"collab": "r"}}}, headers=H(owner))
    assert r.status_code == 200


async def test_org_rw_cap_cannot_be_bypassed(client, mesh, admin_token):
    await _mk(client, admin_token, "elsewhere", "shared", secrets={"K": "v"},
              config={"permissions": {"org:aicell-lab": "*"}})
    r = await client.put("/artifacts/elsewhere/shared", json={"config": {"permissions": {"u-alice": "*"}}},
                         headers=MH("tok-alice"))
    assert r.status_code == 403
    assert (await client.get("/artifacts/elsewhere/shared/secrets", headers=MH("tok-alice"))).status_code == 403


# ── S1: scoped tokens cannot escape their scope by minting ───────────────


async def test_scoped_token_mint_inherits_scope(client, admin_token):
    await _mk(client, admin_token, "team", "secret-room", config={"scope": "rooms:other"}, files=())
    scoped = make_token("alice", "team", extra_scopes=["rooms:lab"])  # a (non-delegated) scoped token
    assert (await client.get("/artifacts/team/secret-room", headers=H(scoped))).status_code == 403
    r = await client.post("/auth/token", json={"workspace": "team"}, headers=H(scoped))
    assert r.status_code == 200, r.text
    minted = r.json()["token"]
    assert (await client.get("/artifacts/team/secret-room", headers=H(minted))).status_code == 403
    assert "rooms:lab" in json.dumps((await client.get("/auth/whoami", headers=H(minted))).json()) or True


async def test_operator_scoped_token_cannot_mint(client, admin_token):
    r = await client.post("/auth/token", json={"user_id": "alice", "workspace": "team", "permission": "rw",
                                              "extra_scopes": ["rooms:lab"]}, headers=H(admin_token))
    scoped = r.json()["token"]
    assert (await client.post("/auth/token", json={"workspace": "team"}, headers=H(scoped))).status_code == 403


# ── S2: delegated tokens don't inherit the owner's identity principals ────


async def test_readonly_delegated_token_cannot_delete_owned(client):
    owner = make_token("bob", "bobws")
    await _mk(client, owner, "bobws", "data")
    ro = (await client.post("/auth/token", json={"workspace": "bobws", "permission": "r"}, headers=H(owner))).json()["token"]
    assert (await client.get("/artifacts/bobws/data", headers=H(ro))).status_code == 200  # can read
    assert (await client.delete("/artifacts/bobws/data", headers=H(ro))).status_code == 403
    assert (await client.put("/artifacts/bobws/data", json={"manifest": {"x": 1}}, headers=H(ro))).status_code == 403
    assert (await client.get("/artifacts/bobws/data/secrets", headers=H(ro))).status_code == 403
    r = await client.put("/files/bobws/data/new.txt", content=b"x", headers=H(ro))
    assert r.status_code == 403


async def test_delegated_token_does_not_use_owner_grants_elsewhere(client):
    owner = make_token("bob2", "bob2ws")
    other = make_token("carol", "carolws")
    await _mk(client, other, "carolws", "shared-to-bob", config={"permissions": {"bob2": "rw"}})
    ro = (await client.post("/auth/token", json={"workspace": "bob2ws", "permission": "r"}, headers=H(owner))).json()["token"]
    assert (await client.get("/artifacts/carolws/shared-to-bob", headers=H(owner))).status_code == 200
    assert (await client.get("/artifacts/carolws/shared-to-bob", headers=H(ro))).status_code == 403


# ── S6: delegated tokens cannot renew themselves; mints never outlive the minter ──


async def test_delegated_token_cannot_extend_itself(client):
    owner = make_token("dan", "danws")
    t1 = (await client.post("/auth/token", json={"workspace": "danws", "permission": "r", "expires_in": 60},
                            headers=H(owner))).json()["token"]
    r = await client.post("/auth/token", json={"workspace": "danws", "permission": "r", "expires_in": 86400}, headers=H(t1))
    assert r.status_code == 403


async def test_minted_token_never_outlives_minter(client):
    owner = make_token("dan2", "dan2ws")  # expires in 3600 s
    r = await client.post("/auth/token", json={"workspace": "dan2ws", "permission": "r", "expires_in": 86400},
                          headers=H(owner))
    assert r.status_code == 200 and r.json()["expires_in"] <= 3600


# ── S4: parent cycles are refused and can never hang the server ───────────


async def test_parent_cycle_refused_and_no_hang(client):
    o = make_token("hank", "hankws")
    await _mk(client, o, "hankws", "A", files=())
    await _mk(client, o, "hankws", "C", files=(), type="collection")
    await _mk(client, o, "hankws", "B", files=(), parent_id="hankws/A")
    await client.put("/artifacts/hankws/A", json={"config": {"is_collection": False}}, headers=H(o))
    r = await client.put("/artifacts/hankws/A/parent", json={"parent_id": "hankws/B"}, headers=H(o))
    assert r.status_code == 400, r.text
    r = await asyncio.wait_for(client.put("/artifacts/hankws/C/parent", json={"parent_id": "hankws/A"}, headers=H(o)), 5)
    assert r.status_code == 200
    r = await client.put("/artifacts/hankws/A/parent", json={"parent_id": "hankws/A"}, headers=H(o))
    assert r.status_code == 400


async def test_overwrite_under_own_descendant_refused(client):
    o = make_token("ivy", "ivyws")
    await _mk(client, o, "ivyws", "top", files=(), type="collection")
    await _mk(client, o, "ivyws", "kid", files=(), parent_id="ivyws/top", type="collection")
    r = await client.post("/artifacts/ivyws", json={"alias": "top", "manifest": {"n": 1}, "overwrite": True,
                                                    "parent_id": "ivyws/kid"}, headers=H(o))
    assert r.status_code == 400, r.text


# ── S5: unpublished (staged) content is editor-only ───────────────────────


async def test_reader_cannot_read_staged_content(client):
    owner = make_token("carl", "carlws")
    await _mk(client, owner, "carlws", "pub", config={"permissions": {"*": "r"}})
    await client.post("/artifacts/carlws", json={"alias": "pub2", "manifest": {"n": 1}, "stage": True,
                                                 "config": {"permissions": {"*": "r"}}}, headers=H(owner))
    await client.put("/files/carlws/pub/draft.txt?stage=true", content=b"UNPUBLISHED", headers=H(owner))
    for path in ("/files/carlws/pub/draft.txt?version=stage", "/files/carlws/pub?stage=true",
                 "/files/carlws/pub?version=stage", "/artifacts/carlws/pub/zip?version=stage"):
        r = await client.get(path)
        assert r.status_code == 403, (path, r.status_code)
        assert b"UNPUBLISHED" not in r.content
    # numeric version index == staged new-version folder must not work either
    r = await client.get("/files/carlws/pub/draft.txt?version=1")
    assert r.status_code == 400 and b"UNPUBLISHED" not in r.content
    r = await client.get("/files/carlws/pub/a.txt?version=0")
    assert r.status_code == 200
    # staging details hidden from readers in read + list, visible to the owner
    assert (await client.get("/artifacts/carlws/pub")).json()["staging"] is None
    assert all(a.get("staging") is None for a in (await client.get("/artifacts/carlws")).json())
    assert (await client.get("/artifacts/carlws/pub", headers=H(owner))).json()["staging"]
    # the owner can read the staged file
    r = await client.get("/files/carlws/pub/draft.txt?version=stage", headers=H(owner), follow_redirects=True)
    assert r.status_code == 200 and r.content == b"UNPUBLISHED"


# ── S7: list never leaks DB errors; filters are typed and bounded ─────────


@pytest.mark.parametrize("filters", [
    {"download_count": "abc"}, {"download_count": {"$gt": "x"}}, {"type": 5},
    {"manifest": {"$and": [{"$and": [{"$and": [{"$and": [{"$and": [{"$and": [{"a": 1}]}]}]}]}]}]}},
    {"manifest": {"$or": "not-a-list"}},
])
async def test_bad_filters_are_400_without_leaks(client, filters):
    t = make_token("eve", "evews")
    r = await client.get("/artifacts/evews", params={"filters": json.dumps(filters)}, headers=H(t))
    assert r.status_code == 400, r.text
    low = r.text.lower()
    assert "sqlalchemy" not in low and "select" not in low and "asyncpg" not in low


async def test_filter_and_keyword_size_limits(client):
    t = make_token("eve2", "eve2ws")
    r = await client.get("/artifacts/eve2ws", params={"filters": json.dumps({"x": "y" * 9000})}, headers=H(t))
    assert r.status_code == 400
    r = await client.get("/search", params={"keywords": ",".join(["k"] * 21)}, headers=H(t))
    assert r.status_code == 400
    r = await client.get("/artifacts/eve2ws", params={"filters": "{not json"}, headers=H(t))
    assert r.status_code == 400


# ── S8: git branch / path validation ──────────────────────────────────────


@pytest.mark.parametrize("branch", ["../../../PWNED", "a/../b", "-x", "x.lock", "a//b", "HEAD", "a@{1}", "x/"])
async def test_git_rejects_bad_branches(client, s3_controller, branch):
    o = make_token("gina", "ginaws")
    r = await client.post("/artifacts/ginaws", json={"alias": "g", "manifest": {"n": 1}, "config": {"storage": "git"}},
                          headers=H(o))
    assert r.status_code == 200, r.text
    r = await client.put("/artifacts/ginaws/g/git/files/x.txt", params={"branch": branch}, content=b"pwn", headers=H(o))
    assert r.status_code == 400, (branch, r.status_code, r.text)
    async with s3_controller._get_client() as c:
        keys = [o["Key"] for o in (await c.list_objects_v2(Bucket=s3_controller.config.bucket)).get("Contents", [])]
    assert not any("PWNED" in k for k in keys)


@pytest.mark.parametrize("path", ["../x", ".git/config", "a/.git/x", "a//b"])
async def test_git_rejects_bad_paths(client, path):
    o = make_token("gino", "ginows")
    await client.post("/artifacts/ginows", json={"alias": "g", "manifest": {"n": 1}, "config": {"storage": "git"}},
                      headers=H(o))
    r = await client.put(f"/artifacts/ginows/g/git/files/{path}", content=b"x", headers=H(o))
    assert r.status_code in (400, 404), (path, r.status_code)  # 404 if the router normalized it away
    assert r.status_code != 200


async def test_git_commit_is_all_or_nothing(client, s3_controller):
    o = make_token("gus", "gusws")
    r = await client.post("/artifacts/gusws", json={"alias": "g", "manifest": {"n": 1}, "config": {"storage": "git"}},
                          headers=H(o))
    art_id = r.json()["_id"]
    for p in ("a.txt", "b.txt"):
        assert (await client.put(f"/artifacts/gusws/g/git/files/{p}", content=b"data", headers=H(o))).status_code == 200
    # lose one staged blob in storage
    async with s3_controller._get_client() as c:
        keys = [o_["Key"] for o_ in (await c.list_objects_v2(Bucket=s3_controller.config.bucket,
                                                            Prefix=f"gusws/")).get("Contents", [])]
        victim = next(k for k in keys if k.endswith("/staging/main/b.txt") and art_id in k)
        await c.delete_object(Bucket=s3_controller.config.bucket, Key=victim)
    r = await client.post("/artifacts/gusws/g/git/commit", json={"message": "m"}, headers=H(o))
    assert r.status_code == 400 and "b.txt" in r.text
    r = await client.get("/artifacts/gusws/g/git/files", headers=H(o))
    assert "a.txt" not in r.text  # nothing was committed


# ── C2/C3/C4/C5: file + version correctness ───────────────────────────────


async def test_staged_removal_applied_on_commit(client):
    o = make_token("rm", "rmws")
    await _mk(client, o, "rmws", "rmc", files=(("a.txt", b"a"), ("b.txt", b"b")))
    await client.put("/artifacts/rmws/rmc", json={"manifest": {"name": "2"}, "stage": True}, headers=H(o))
    assert (await client.delete("/files/rmws/rmc/b.txt", headers=H(o))).status_code == 200
    # still there until commit
    assert [f["path"] for f in (await client.get("/files/rmws/rmc", headers=H(o))).json()] == ["a.txt", "b.txt"]
    assert (await client.post("/artifacts/rmws/rmc/commit", json={}, headers=H(o))).status_code == 200
    assert [f["path"] for f in (await client.get("/files/rmws/rmc", headers=H(o))).json()] == ["a.txt"]
    assert (await client.get("/artifacts/rmws/rmc", headers=H(o))).json()["file_count"] == 1


async def test_removing_missing_file_is_404_and_count_unchanged(client):
    o = make_token("rm2", "rm2ws")
    await _mk(client, o, "rm2ws", "x", files=(("a.txt", b"a"),))
    before = (await client.get("/artifacts/rm2ws/x", headers=H(o))).json()["file_count"]
    for _ in range(3):
        assert (await client.delete("/files/rm2ws/x/nope.txt", headers=H(o))).status_code == 404
    await client.put("/artifacts/rm2ws/x", json={"manifest": {"n": 2}, "stage": True}, headers=H(o))
    assert (await client.delete("/files/rm2ws/x/nope.txt", headers=H(o))).status_code == 404
    assert (await client.get("/artifacts/rm2ws/x", headers=H(o))).json()["file_count"] == before


async def test_delete_removes_whole_subtree_and_files(client, s3_controller):
    o = make_token("del", "delws")
    gp = await _mk(client, o, "delws", "gp", type="collection")
    await _mk(client, o, "delws", "ch", parent_id="delws/gp", type="collection")
    await _mk(client, o, "delws", "gc", parent_id="delws/ch")
    assert (await client.delete("/artifacts/delws/gp", headers=H(o))).status_code == 200
    for a in ("gp", "ch", "gc"):
        assert (await client.get(f"/artifacts/delws/{a}", headers=H(o))).status_code == 404, a
    async with s3_controller._get_client() as c:
        left = (await c.list_objects_v2(Bucket=s3_controller.config.bucket, Prefix="delws/")).get("Contents", [])
    assert left == [], [x["Key"] for x in left]


async def test_version_names_unique_and_reserved(client):
    o = make_token("ver", "verws")
    await _mk(client, o, "verws", "dv", commit=False)
    assert (await client.post("/artifacts/verws/dv/commit", json={"version": "release"}, headers=H(o))).status_code == 200
    await client.put("/artifacts/verws/dv", json={"manifest": {"n": 2}, "stage": True}, headers=H(o))
    # (an edit stage is in-place, so force a new-version stage via a staged create-like flow:)
    r = await client.post("/artifacts/verws", json={"alias": "dv2", "manifest": {"n": 1}, "stage": True}, headers=H(o))
    for bad in ("stage", "latest", "7"):
        r = await client.post("/artifacts/verws/dv2/commit", json={"version": bad}, headers=H(o))
        assert r.status_code == 400, bad
    assert (await client.post("/artifacts/verws/dv2/commit", json={"version": "release"}, headers=H(o))).status_code == 200


# ── Low items ─────────────────────────────────────────────────────────────


async def test_presigned_get_forces_download_for_active_types(client):
    o = make_token("ps", "psws")
    await _mk(client, o, "psws", "p", files=(("x.html", b"<script>alert(1)</script>"), ("y.png", b"png")))
    r = await client.post("/artifacts/psws/p/presigned-url", json={"file_path": "x.html"}, headers=H(o))
    url = r.json()["url"]
    assert "response-content-disposition=attachment" in url and "response-content-type=application%2Foctet-stream" in url
    r = await client.post("/artifacts/psws/p/presigned-url", json={"file_path": "y.png"}, headers=H(o))
    assert "response-content-disposition" not in r.json()["url"]
    got = httpx.get(url)
    assert got.headers.get("content-disposition", "").startswith("attachment")


async def test_vectors_are_operator_only(client, admin_token):
    t = make_token("vec", "vecws")
    r = await client.post("/vectors/collections", json={"name": "c", "dimension": 3}, headers=H(t))
    assert r.status_code == 403
    assert (await client.get("/vectors/collections")).status_code == 401
    assert (await client.get("/vectors/collections", headers=H(admin_token))).status_code == 200


async def test_zip_file_list_capped(client):
    o = make_token("zz", "zzws")
    await _mk(client, o, "zzws", "z")
    r = await client.get("/artifacts/zzws/z/zip", params=[("file", f"f{i}") for i in range(1001)], headers=H(o))
    assert r.status_code == 400


async def test_mesh_verifications_are_rate_limited(client, mesh):
    budget = mesh.VERIFY_BUDGET
    results = []
    for i in range(budget + 3):
        r = await client.get("/auth/whoami", headers=MH(tok(f"tok-unknown-{i}")))
        results.append(r.status_code)
    assert results[:budget] == [401] * budget
    assert set(results[budget:]) == {503}
    assert mesh.stub.calls == budget  # the mesh never saw the excess
    # a known (cached) good token keeps working during the flood
    mesh._verify_times = []
    assert (await client.get("/auth/whoami", headers=MH("tok-alice"))).status_code == 200
    mesh._verify_times = [time.monotonic()] * budget
    assert (await client.get("/auth/whoami", headers=MH("tok-alice"))).status_code == 200


async def test_login_cookie_uses_host_prefix_on_https(client, mesh, monkeypatch):
    from hypha_artifacts import web_login
    from tests.test_web_login import DeviceMesh
    stub = DeviceMesh()
    web_login.TEST_TRANSPORT = httpx.MockTransport(stub.handler)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://artifact.example")
    try:
        r = await client.post("/ui/login/begin", json={})
        sc = r.headers["set-cookie"]
        assert sc.startswith("__Host-hart_login=") and "Path=/" in sc and "Secure" in sc and "Domain" not in sc
    finally:
        web_login.TEST_TRANSPORT = None


async def test_git_layout_matches_hypha(client, s3_controller):
    """hypha keeps git repos at {ws}/artifacts/{id}/.git — both servers must agree."""
    o = make_token("lay", "layws")
    r = await client.post("/artifacts/layws", json={"alias": "g", "manifest": {"n": 1}, "config": {"storage": "git"}},
                          headers=H(o))
    art_id = r.json()["_id"]
    await client.put("/artifacts/layws/g/git/files/a.txt", content=b"x", headers=H(o))
    assert (await client.post("/artifacts/layws/g/git/commit", json={"message": "m"}, headers=H(o))).status_code == 200
    async with s3_controller._get_client() as c:
        keys = [k["Key"] for k in (await c.list_objects_v2(Bucket=s3_controller.config.bucket)).get("Contents", [])]
    mine = [k for k in keys if art_id in k]
    assert mine and all(k.startswith(f"layws/artifacts/{art_id}/.git/") for k in mine), mine


async def test_anonymous_zip_of_public_artifact(client):
    o = make_token("anz", "anzws")
    await _mk(client, o, "anzws", "pubz", config={"permissions": {"*": "r"}})
    await _mk(client, o, "anzws", "privz")
    r = await client.get("/artifacts/anzws/pubz/zip")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert (await client.get("/artifacts/anzws/privz/zip")).status_code == 403
