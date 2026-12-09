"""Real-app scenarios: bioimage.io and RI-SCALE model-hub replayed against the
hypha-compatible surface (``/{ws}/artifacts/...`` + ``/{ws}/services/artifact-manager/...``).

Each test follows what the app actually does (see docs/MIGRATION.md): a public collection
that any signed-in user may submit drafts to, reviewers who accept + commit, anonymous
catalogue browsing, weighted download counting, presigned + multipart uploads, new versions.
"""

import io
import zipfile

import httpx
import pytest

from tests.conftest import make_token

ADMIN = {"Authorization": "Bearer test-admin-token"}


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


ALICE = make_token("alice", "ws-user-alice")
BOB = make_token("bob", "ws-user-bob")
REVIEWER = make_token("rev", "ws-user-rev")


async def rpc(client, method, token=None, _status=200, **kwargs):
    r = await client.post(f"/public/services/artifact-manager/{method}", json=kwargs,
                          headers=H(token) if token else {})
    assert r.status_code == _status, (method, r.status_code, r.text)
    return r.json()


async def put_url(url: str, data: bytes):
    """PUT to a presigned URL the way a browser upload does — retried on a dropped
    connection (the local MinIO occasionally resets one under the parallel suite)."""
    for attempt in range(3):
        try:
            async with httpx.AsyncClient() as s3:
                r = await s3.put(url, content=data)
            break
        except httpx.TransportError:
            if attempt == 2:
                raise
    assert r.status_code == 200, r.text
    return r


@pytest.fixture
async def zoo(client):
    """bioimage.io's collection: public read, any signed-in user drafts, reviewer accepts."""
    r = await client.post("/artifacts/bioimage-io", headers=ADMIN, json={
        "alias": "bioimage.io", "type": "collection",
        "manifest": {"name": "BioImage Model Zoo"},
        "config": {
            "permissions": {"*": "r", "@": "r+", "rev": "rw+"},
            "id_parts": {"animal_adjective": ["brave", "calm"], "animal": ["otter", "lynx"]},
        },
    })
    assert r.status_code == 200, r.text
    return "bioimage-io/bioimage.io"


async def submit(client, zoo, token=ALICE, name="unet", files=None):
    """The upload page: staged child with an animal alias, files via presigned PUT."""
    art = await rpc(client, "create", token, parent_id=zoo, alias="{animal_adjective}-{animal}",
                    type="model", manifest={"name": name, "status": "request-review"}, stage=True)
    files = files or {"rdf.yaml": (b"name: unet\n", 0), "weights.pt": (b"W" * 1000, 1)}
    for path, (data, weight) in files.items():
        url = await rpc(client, "put_file", token, artifact_id=art["id"], file_path=path,
                        download_weight=weight)
        await put_url(url, data)
    return art


async def accept(client, art_id):
    await rpc(client, "edit", REVIEWER, artifact_id=art_id, stage=True,
              manifest={"name": "unet", "status": "accepted"})
    return await rpc(client, "commit", REVIEWER, artifact_id=art_id, comment="accepted")


# ── bioimage.io ──────────────────────────────────────────────────────────


async def test_submission_review_and_public_catalogue(client, zoo):
    art = await submit(client, zoo)
    ws, alias = art["id"].split("/")
    assert ws == "bioimage-io"
    adj, animal = alias.split("-")
    assert adj in ("brave", "calm") and animal in ("otter", "lynx")

    # drafts are not in the public catalogue
    page = (await client.get(f"/bioimage-io/artifacts/bioimage.io/children?pagination=true")).json()
    assert page["total"] == 0 and page["items"] == []
    # … and their files are not public
    assert (await client.get(f"/bioimage-io/artifacts/{alias}/files/rdf.yaml?stage=true")).status_code in (401, 403)

    # hypha parity: the creator holds "*" on their own submission; other contributors (r+)
    # may not publish it
    assert art["config"]["permissions"] == {"alice": "*"}
    await rpc(client, "commit", BOB, _status=403, artifact_id=art["id"])

    committed = await accept(client, art["id"])
    assert committed["manifest"]["status"] == "accepted"
    assert [v["version"] for v in committed["versions"]] == ["v0"]
    # weights recorded at upload become config.download_weights (rdf.yaml had weight 0)
    assert committed["config"]["download_weights"] == {"weights.pt": 1.0}

    page = (await client.get("/bioimage-io/artifacts/bioimage.io/children?pagination=true")).json()
    assert page["total"] == 1 and page["items"][0]["id"] == art["id"]

    listing = (await client.get(f"/bioimage-io/artifacts/{alias}/files/")).json()
    assert {(i["name"], i["type"]) for i in listing} == {("rdf.yaml", "file"), ("weights.pt", "file")}
    assert next(i for i in listing if i["name"] == "weights.pt")["size"] == 1000


async def test_weighted_download_counting_and_zip(client, zoo):
    art = await submit(client, zoo)
    await accept(client, art["id"])
    _, alias = art["id"].split("/")
    base = f"/bioimage-io/artifacts/{alias}"

    assert (await client.get(f"{base}/files/rdf.yaml")).content == b"name: unet\n"
    assert (await client.get(base)).json()["download_count"] == 0   # weight 0
    r = await client.get(f"{base}/files/weights.pt")
    assert r.status_code == 200 and len(r.content) == 1000
    assert (await client.get(base)).json()["download_count"] == 1
    await client.get(f"{base}/files/weights.pt?silent=true")
    assert (await client.get(base)).json()["download_count"] == 1

    r = await client.get(f"{base}/create-zip-file")
    assert r.status_code == 200 and int(r.headers["content-length"]) == len(r.content)
    assert sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == ["rdf.yaml", "weights.pt"]


async def test_redirect_download_counts_too(client, zoo):
    art = await submit(client, zoo)
    await accept(client, art["id"])
    _, alias = art["id"].split("/")
    r = await client.get(f"/bioimage-io/artifacts/{alias}/files/weights.pt?use_proxy=false")
    assert r.status_code == 307
    async with httpx.AsyncClient() as s3:
        assert (await s3.get(r.headers["location"])).content == b"W" * 1000
    assert (await client.get(f"/bioimage-io/artifacts/{alias}")).json()["download_count"] == 1


async def test_new_version_keeps_old_version(client, zoo):
    art = await submit(client, zoo)
    await accept(client, art["id"])
    _, alias = art["id"].split("/")
    await rpc(client, "edit", REVIEWER, artifact_id=art["id"], stage=True, version="new",
              manifest={"name": "unet", "status": "accepted", "v": 2})
    url = await rpc(client, "put_file", REVIEWER, artifact_id=art["id"], file_path="weights.pt")
    await put_url(url, b"V2")
    out = await rpc(client, "commit", REVIEWER, artifact_id=art["id"])
    assert [v["version"] for v in out["versions"]] == ["v0", "v1"]
    base = f"/bioimage-io/artifacts/{alias}/files"
    assert (await client.get(f"{base}/weights.pt")).content == b"V2"
    assert (await client.get(f"{base}/weights.pt?version=v0")).content == b"W" * 1000
    # the RPC get_file hands out a presigned URL for an old version too
    url = await rpc(client, "get_file", None, artifact_id=art["id"], file_path="weights.pt", version="v0")
    async with httpx.AsyncClient() as s3:
        assert (await s3.get(url)).content == b"W" * 1000


async def test_discard_restores_committed_state(client, zoo):
    art = await submit(client, zoo)
    await accept(client, art["id"])
    _, alias = art["id"].split("/")
    await rpc(client, "edit", REVIEWER, artifact_id=art["id"], stage=True, manifest={"name": "broken"})
    url = await rpc(client, "put_file", REVIEWER, artifact_id=art["id"], file_path="weights.pt")
    await put_url(url, b"oops")
    await rpc(client, "discard", REVIEWER, artifact_id=art["id"])
    got = await rpc(client, "read", None, artifact_id=art["id"])
    assert got["manifest"]["name"] == "unet" and got["staging"] is None
    assert (await client.get(f"/bioimage-io/artifacts/{alias}/files/weights.pt")).content == b"W" * 1000


async def test_other_contributors_cannot_take_over(client, zoo):
    art = await submit(client, zoo)
    await rpc(client, "edit", BOB, _status=403, artifact_id=art["id"], manifest={"name": "pwned"}, stage=True)
    await rpc(client, "commit", BOB, _status=403, artifact_id=art["id"])
    await rpc(client, "delete", BOB, _status=403, artifact_id=art["id"])
    await rpc(client, "reset_stats", BOB, _status=403, artifact_id=art["id"])
    # the owner may keep editing their own draft
    await rpc(client, "edit", ALICE, artifact_id=art["id"], stage=True, manifest={"name": "unet2"})


async def test_catalogue_order_and_pagination(client, zoo):
    ids = []
    for i in range(7):
        r = await client.post("/artifacts/bioimage-io", headers=ADMIN, json={
            "alias": f"model-{i}", "parent_id": zoo, "manifest": {"name": f"m{i}"}})
        assert r.status_code == 200, r.text
        ids.append(r.json()["id"])
    for n, aid in enumerate(ids[:3]):          # m0..m2 get 1..3 downloads
        r = await client.put(f"/files/{aid}/x.txt", headers=ADMIN, content=b"x")
        assert r.status_code == 200, r.text
        for _ in range(n + 1):
            assert (await client.get(f"/{aid.split('/')[0]}/artifacts/{aid.split('/')[1]}/files/x.txt")).status_code == 200
    top = (await client.get("/bioimage-io/artifacts/bioimage.io/children?order_by=download_count>&limit=3")).json()
    assert [a["id"] for a in top] == [ids[2], ids[1], ids[0]]
    p1 = (await client.get("/bioimage-io/artifacts/bioimage.io/children?pagination=true&limit=3&offset=0"
                           "&order_by=created_at<")).json()
    p3 = (await client.get("/bioimage-io/artifacts/bioimage.io/children?pagination=true&limit=3&offset=6"
                           "&order_by=created_at<")).json()
    assert p1["total"] == 7 and [a["id"] for a in p1["items"]] == ids[:3]
    assert [a["id"] for a in p3["items"]] == ids[6:]
    desc = (await client.get("/bioimage-io/artifacts/bioimage.io/children?order_by=created_at>&limit=2")).json()
    assert [a["id"] for a in desc] == ids[::-1][:2]
    # keyword search on the collection
    hits = (await client.get("/bioimage-io/artifacts/bioimage.io/children?keywords=m4")).json()
    assert [a["id"] for a in hits] == [ids[4]]
    # OR mode is refused rather than silently treated as AND
    assert (await client.get("/bioimage-io/artifacts/bioimage.io/children?mode=OR")).status_code == 400


async def test_reset_stats_route_and_method(client, zoo):
    art = await submit(client, zoo)
    await accept(client, art["id"])
    ws, alias = art["id"].split("/")
    await client.get(f"/{ws}/artifacts/{alias}/files/weights.pt")
    assert (await client.get(f"/{ws}/artifacts/{alias}")).json()["download_count"] == 1
    r = await client.post(f"/artifacts/{ws}/{alias}/reset-stats", headers=H(BOB))
    assert r.status_code == 403
    r = await client.post(f"/artifacts/{ws}/{alias}/reset-stats", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert (await client.get(f"/{ws}/artifacts/{alias}")).json()["download_count"] == 0
    # rw+ (the reviewer) is not enough: resetting counters needs "*" (hypha parity)
    await rpc(client, "reset_stats", REVIEWER, _status=403, artifact_id=art["id"])
    await rpc(client, "reset_stats", ALICE, artifact_id=art["id"])   # the creator holds "*"


# ── model-hub ────────────────────────────────────────────────────────────


@pytest.fixture
async def hub(client):
    r = await client.post("/artifacts/ri-scale", headers=ADMIN, json={
        "alias": "ai-model-hub", "type": "collection", "manifest": {"name": "AI Model Hub"},
        "config": {"permissions": {"*": "r", "@": "r+"}},
    })
    assert r.status_code == 200, r.text
    return "ri-scale/ai-model-hub"


async def test_modelhub_uuid_alias_and_multipart_upload(client, hub):
    art = await rpc(client, "create", ALICE, parent_id=hub, alias="{uuid}", type="model",
                    manifest={"name": "big model"}, stage=True)
    alias = art["id"].split("/")[1]
    assert len(alias) == 36 and alias.count("-") == 4

    part1, part2 = b"a" * (5 * 1024 * 1024), b"b" * 1234
    mp = await rpc(client, "put_file_start_multipart", ALICE, artifact_id=art["id"],
                   file_path="model/weights.bin", part_count=2, download_weight=1)
    assert [p["part_number"] for p in mp["parts"]] == [1, 2]
    etags = []
    for p, data in zip(mp["parts"], (part1, part2)):
        r = await put_url(p["url"], data)
        etags.append({"part_number": p["part_number"], "etag": r.headers["etag"]})
    # hypha's complete call names only the upload id — the path is looked up
    out = await rpc(client, "put_file_complete_multipart", ALICE, artifact_id=art["id"],
                    upload_id=mp["upload_id"], parts=etags)
    assert out["success"] is True

    files = await rpc(client, "list_files", ALICE, artifact_id=art["id"], dir_path="model", stage=True)
    assert files == [{"name": "weights.bin", "type": "file", "size": len(part1) + len(part2),
                      "last_modified": files[0]["last_modified"]}]
    top = await rpc(client, "list_files", ALICE, artifact_id=art["id"], stage=True)
    assert top == [{"name": "model", "type": "directory"}]


async def test_modelhub_http_multipart_routes(client, hub):
    art = await rpc(client, "create", ALICE, parent_id=hub, alias="m-http", manifest={"name": "x"}, stage=True)
    ws, alias = art["id"].split("/")
    r = await client.post(f"/{ws}/artifacts/{alias}/create-multipart-upload?path=w.bin&part_count=1",
                          headers=H(ALICE))
    assert r.status_code == 200, r.text
    mp = r.json()
    put = await put_url(mp["parts"][0]["url"], b"tiny")
    r = await client.post(f"/{ws}/artifacts/{alias}/complete-multipart-upload", headers=H(ALICE),
                          json={"upload_id": mp["upload_id"],
                                "parts": [{"part_number": 1, "etag": put.headers["etag"]}]})
    assert r.status_code == 200, r.text
    r = await client.get(f"/{ws}/artifacts/{alias}/files/w.bin?stage=true", headers=H(ALICE))
    assert r.content == b"tiny"
    # forged / malformed upload ids are client errors, never a crash
    for bad, code in (("nope", 404), ("hart1:!!!:x", 400), ("hart1:" + "Li4veA" + ":x", 400)):
        r = await client.post(f"/{ws}/artifacts/{alias}/complete-multipart-upload", headers=H(ALICE),
                              json={"upload_id": bad, "parts": [{"part_number": 1, "etag": "x"}]})
        assert r.status_code in (code, 404), (bad, r.status_code, r.text)
        assert r.status_code < 500


async def test_modelhub_direct_put_and_secrets(client, hub):
    art = await rpc(client, "create", ALICE, parent_id=hub, alias="m-put", manifest={"name": "x"}, stage=True)
    ws, alias = art["id"].split("/")
    r = await client.put(f"/{ws}/artifacts/{alias}/files/docs/README.md?download_weight=0",
                         headers=H(ALICE), content=b"# hi")
    assert r.status_code == 200, r.text
    await rpc(client, "set_secret", ALICE, artifact_id=art["id"], secret_name="HF_TOKEN", secret_value="s3cr3t")
    assert await rpc(client, "get_secret", ALICE, artifact_id=art["id"], secret_name="HF_TOKEN") == "s3cr3t"
    await rpc(client, "get_secret", BOB, _status=403, artifact_id=art["id"], secret_name="HF_TOKEN")
    r = await client.post("/public/services/artifact-manager/get_secret",
                          json={"artifact_id": art["id"], "secret_name": "HF_TOKEN"})
    assert r.status_code == 401
    assert "s3cr3t" not in (await client.get(f"/{ws}/artifacts/{alias}", headers=H(ALICE))).text


async def test_remove_file_and_recursive_delete(client, hub):
    art = await submit(client, hub, files={"a.txt": (b"a", 0), "b.txt": (b"b", 0)})
    await rpc(client, "remove_file", ALICE, artifact_id=art["id"], file_path="b.txt")
    names = [f["name"] for f in await rpc(client, "list_files", ALICE, artifact_id=art["id"], stage=True)]
    assert names == ["a.txt"]
    # a collection with children is not deleted unless asked to be recursive
    r = await client.post("/artifacts/ri-scale", headers=ADMIN, json={
        "alias": "sub", "type": "collection", "manifest": {"name": "sub"}})
    child = await rpc(client, "create", "test-admin-token", parent_id="ri-scale/sub", alias="leaf",
                      manifest={"name": "leaf"})
    await rpc(client, "delete", "test-admin-token", _status=400, artifact_id="ri-scale/sub")
    await rpc(client, "delete", "test-admin-token", artifact_id="ri-scale/sub", recursive=True, delete_files=True)
    assert (await client.get("/ri-scale/artifacts/leaf")).status_code == 404
    assert child["id"] == "ri-scale/leaf"


# ── the shim itself ──────────────────────────────────────────────────────


async def test_rpc_id_forms_and_gateway_rules(client, zoo):
    art = await submit(client, zoo)
    await accept(client, art["id"])
    # internal id and GET with JSON-decoded query values, as hypha's HTTP gateway does
    internal = (await rpc(client, "read", None, artifact_id=art["id"]))["_id"]
    r = await client.get(f"/public/services/artifact-manager/read?artifact_id={internal}&silent=true")
    assert r.status_code == 200 and r.json()["id"] == art["id"]
    # bare alias = the caller's own workspace
    own = await rpc(client, "create", ALICE, alias="notes", manifest={"name": "n"})
    assert own["id"] == "ws-user-alice/notes"
    assert (await rpc(client, "read", ALICE, artifact_id="notes"))["id"] == "ws-user-alice/notes"

    assert (await client.post("/public/services/other-svc/read", json={})).status_code == 404
    assert (await client.post("/public/services/artifact-manager/drop_tables", json={})).status_code == 404
    assert (await client.post("/public/services/artifact-manager/create",
                              json={"manifest": {"name": "x"}})).status_code == 401
    r = await client.post("/public/services/artifact-manager/read", json={"artifact_id": art["id"], "bogus": 1})
    assert r.status_code == 200   # extra hypha kwargs are ignored, not an error
    # a caller-supplied hypha "context" cannot impersonate anyone
    r = await client.post("/public/services/artifact-manager/create", headers=H(BOB), json={
        "alias": "x", "workspace": "ws-user-alice", "manifest": {"name": "x"},
        "context": {"user": {"id": "alice"}, "ws": "ws-user-alice"}})
    assert r.status_code == 403
    # the shim never widens access: anonymous cannot read a private workspace's artifact
    await rpc(client, "read", None, _status=403, artifact_id="ws-user-alice/notes")
    await rpc(client, "list_files", None, _status=400, artifact_id="notes")


async def test_compat_paths_are_validated(client, zoo):
    art = await submit(client, zoo)
    await accept(client, art["id"])
    ws, alias = art["id"].split("/")
    assert (await client.get(f"/{ws}/artifacts/{alias}/files/nothing-here/")).status_code == 404
    r = await client.get(f"/{ws}/artifacts/{alias}/files/..%2F..%2Fsecrets")
    assert r.status_code in (400, 404)
    await rpc(client, "put_file", ALICE, _status=400, artifact_id=art["id"], file_path="../x")
    await rpc(client, "put_file_start_multipart", ALICE, _status=400, artifact_id=art["id"],
              file_path="x.bin", part_count=0)


async def test_mesh_policy_allow_any_user():
    from hypha_artifacts.mesh_auth import MeshAccessConfig, MeshAuthenticator
    with pytest.raises(ValueError):
        MeshAccessConfig.from_dict({})
    cfg = MeshAccessConfig.from_dict({"allow_any_user": True, "org_workspaces": {"lab": {"lab-ws": "rw"}},
                                      "allowed_orgs": ["lab"]})
    auth = MeshAuthenticator(cfg)
    try:
        outsider = auth.build_user("u-x", ["some-org"])
        assert set(outsider.scope.workspaces) == {"ws-user-u-x"}   # only their own workspace
        member = auth.build_user("u-y", ["lab"])
        assert "lab-ws" in member.scope.workspaces
        with pytest.raises(Exception):
            auth.build_user("guest:abc", [])
    finally:
        await auth.aclose()
