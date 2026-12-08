"""Hypha-mesh auth: tokens verified by the mesh, admitted by org, mapped to workspaces."""

import json

import httpx
import pytest
import pytest_asyncio

from hypha_artifacts.mesh_auth import MeshAccessConfig, MeshAuthenticator, set_mesh_authenticator
from tests.conftest import make_token

# token -> mesh service-access response (None = 401)
MESH_USERS = {
    "tok-alice": {"ok": True, "user_id": "u-alice", "orgs": ["aicell-lab"], "allowed": True,
                  "confined": False, "workspace": "w-alice", "workspace_orgs": []},
    "tok-bob": {"ok": True, "user_id": "u-bob", "orgs": ["other-org"], "allowed": True,
                "confined": False, "workspace": "w-bob", "workspace_orgs": []},
    "tok-carol": {"ok": True, "user_id": "u-carol", "orgs": [], "allowed": True,
                  "confined": False, "workspace": "w-carol", "workspace_orgs": []},
    "tok-dave": {"ok": True, "user_id": "u-dave", "orgs": ["aicell-lab"], "allowed": True,
                 "confined": False, "workspace": "w-dave", "workspace_orgs": []},
    "tok-old-server": {"ok": True, "user_id": "u-alice", "allowed": True, "confined": False},
    "tok-guest": {"ok": True, "user_id": "guest:abc", "orgs": [], "allowed": True, "confined": False},
}

LAB_WS = "aicell-lab-data"

import base64 as _b64

_HDR = _b64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")


def tok(name: str) -> str:
    """A mesh-shaped (HS256 JWT) token whose payload segment names a stub user."""
    if name.count(".") == 2:
        return name
    return f"{_HDR}.{_b64.urlsafe_b64encode(name.encode()).decode().rstrip('=')}.sig"


def _name(token: str) -> str:
    mid = token.split(".")[1]
    return _b64.urlsafe_b64decode(mid + "=" * (-len(mid) % 4)).decode()


class MeshStub:
    def __init__(self):
        self.calls = 0
        self.down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        assert request.url.path == "/auth/token/service-access"
        assert json.loads(request.content) == {"service_id": "hypha-artifacts"}
        if self.down:
            raise httpx.ConnectError("mesh down")
        token = request.headers.get("authorization", "")[7:]
        data = MESH_USERS.get(_name(token))
        if data is None:
            return httpx.Response(401, json={"ok": False, "error": "invalid"})
        return httpx.Response(200, json=data)


@pytest.fixture
def mesh_config():
    return MeshAccessConfig.from_dict({
        "auth_url": "https://mesh.test",
        "allowed_orgs": ["aicell-lab"],
        "allowed_users": ["u-carol"],
        "org_workspaces": {"aicell-lab": {LAB_WS: "rw"}},
        "user_workspaces": {"u-dave": {LAB_WS: "a"}, "u-carol": {LAB_WS: "r"}},
        "user_aliases": {"u-alice": ["github|1"]},
    })


@pytest_asyncio.fixture
async def mesh(mesh_config):
    stub = MeshStub()
    auth = MeshAuthenticator(mesh_config, transport=httpx.MockTransport(stub.handler))
    auth.stub = stub
    set_mesh_authenticator(auth)
    yield auth
    set_mesh_authenticator(None)
    await auth.aclose()


def H(token):
    if token.startswith("tok-"):
        token = tok(token)
    return {"Authorization": f"Bearer {token}"}


# ── Unit: policy + caching ───────────────────────────────────────────────


async def test_org_member_admitted_and_mapped(mesh):
    u = await mesh.authenticate(tok("tok-alice"))
    assert u.id == "u-alice" and u.orgs == ["aicell-lab"] and u.aliases == ["github|1"]
    assert u.get_permission(LAB_WS).value == "rw"
    assert u.get_permission("ws-user-u-alice").value == "a"
    assert u.get_permission("some-other-ws") is None


async def test_user_grant_upgrades_org_grant(mesh):
    u = await mesh.authenticate(tok("tok-dave"))
    assert u.get_permission(LAB_WS).value == "a"


async def test_allowlisted_collaborator_without_org(mesh):
    u = await mesh.authenticate(tok("tok-carol"))
    assert u.get_permission(LAB_WS).value == "r"


@pytest.mark.parametrize("token,status", [
    ("tok-bob", 403),          # wrong org
    ("tok-unknown", 401),      # mesh says invalid
    ("tok-old-server", 401),   # no orgs attested -> fail closed
    ("tok-guest", 403),        # share-link guest
])
async def test_rejections(mesh, token, status):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        await mesh.authenticate(tok(token))
    assert e.value.status_code == status


async def test_caching(mesh):
    await mesh.authenticate(tok("tok-alice"))
    await mesh.authenticate(tok("tok-alice"))
    assert mesh.stub.calls == 1
    from fastapi import HTTPException
    # definite rejections are cached briefly (rate-limit protection)
    for _ in range(3):
        with pytest.raises(HTTPException):
            await mesh.authenticate(tok("tok-unknown"))
    assert mesh.stub.calls == 2
    # garbage never reaches the mesh at all
    for junk in ("not-a-jwt", "a.b", "x.y.z"):
        with pytest.raises(HTTPException) as e:
            await mesh.authenticate(junk)
        assert e.value.status_code == 401
    assert mesh.stub.calls == 2


async def test_outage_not_cached(mesh):
    from fastapi import HTTPException
    mesh.stub.down = True
    with pytest.raises(HTTPException):
        await mesh.authenticate(tok("tok-alice"))
    mesh.stub.down = False
    u = await mesh.authenticate(tok("tok-alice"))
    assert u.id == "u-alice"


async def test_cached_user_is_not_shared_mutable(mesh):
    a = await mesh.authenticate(tok("tok-alice"))
    a.scope.workspaces["*"] = a.scope.workspaces[LAB_WS]
    b = await mesh.authenticate(tok("tok-alice"))
    assert "*" not in b.scope.workspaces


async def test_mesh_down_is_503(mesh):
    from fastapi import HTTPException
    mesh.stub.down = True
    with pytest.raises(HTTPException) as e:
        await mesh.authenticate(tok("tok-alice"))
    assert e.value.status_code == 503


async def test_require_service_scope(mesh_config):
    from fastapi import HTTPException
    mesh_config.require_service_scope = True
    stub = MeshStub()
    auth = MeshAuthenticator(mesh_config, transport=httpx.MockTransport(stub.handler))
    with pytest.raises(HTTPException) as e:
        await auth.authenticate(tok("tok-alice"))  # confined=False
    assert e.value.status_code == 403
    await auth.aclose()


def test_config_validation():
    with pytest.raises(ValueError):
        MeshAccessConfig.from_dict({"allowed_orgs": []})  # admits nobody
    with pytest.raises(ValueError):
        MeshAccessConfig.from_dict({"allowed_orgs": ["x"], "org_workspaces": {"x": {"w": "superuser"}}})
    with pytest.raises(ValueError):
        MeshAccessConfig.from_dict({"allowed_orgs": ["x"], "typo_key": 1})


# ── HTTP: end-to-end through the app ─────────────────────────────────────


async def test_http_org_member_full_cycle(client, mesh):
    r = await client.post(f"/artifacts/{LAB_WS}", json={"alias": "ds1", "type": "dataset",
                          "manifest": {"name": "DS1"}, "stage": True}, headers=H("tok-alice"))
    assert r.status_code == 200, r.text
    r = await client.put(f"/files/{LAB_WS}/ds1/a/b.txt?stage=true", content=b"hello", headers=H("tok-alice"))
    assert r.status_code == 200, r.text
    r = await client.post(f"/artifacts/{LAB_WS}/ds1/commit", json={}, headers=H("tok-alice"))
    assert r.status_code == 200, r.text
    r = await client.get(f"/files/{LAB_WS}/ds1/a/b.txt", headers=H("tok-alice"), follow_redirects=True)
    assert r.status_code == 200 and r.content == b"hello"
    # carol (collaborator, read-only) can read but not write
    r = await client.get(f"/files/{LAB_WS}/ds1/a/b.txt", headers=H("tok-carol"), follow_redirects=True)
    assert r.status_code == 200
    r = await client.put(f"/files/{LAB_WS}/ds1/c.txt?stage=true", content=b"x", headers=H("tok-carol"))
    assert r.status_code == 403


async def test_http_non_member_and_bad_token(client, mesh):
    r = await client.get(f"/artifacts/{LAB_WS}", headers=H("tok-bob"))
    assert r.status_code == 403
    # an invalid token is a 401 even on optional-auth routes (no silent anonymous downgrade)
    r = await client.get(f"/artifacts/{LAB_WS}", headers=H("tok-unknown"))
    assert r.status_code == 401


async def test_org_principal_on_artifact(client, mesh, admin_token):
    """An artifact in a workspace alice has no grant on, shared to org:aicell-lab."""
    r = await client.post("/artifacts/elsewhere", json={
        "alias": "shared", "manifest": {"name": "S"},
        "config": {"permissions": {"org:aicell-lab": "*"}}}, headers=H(admin_token))
    assert r.status_code == 200, r.text
    r = await client.get("/artifacts/elsewhere/shared", headers=H("tok-alice"))
    assert r.status_code == 200
    r = await client.get("/artifacts/elsewhere/shared/secrets", headers=H("tok-alice"))
    assert r.status_code == 403  # org grant "*" is capped to rw: no get_secret
    r = await client.delete("/artifacts/elsewhere/shared", headers=H("tok-alice"))
    assert r.status_code == 403  # ...and no delete


async def test_legacy_alias_principal(client, mesh, admin_token):
    r = await client.post("/artifacts/legacy-ws", json={
        "alias": "mine", "manifest": {"name": "M"},
        "config": {"permissions": {"github|1": "rw"}}}, headers=H(admin_token))
    assert r.status_code == 200, r.text
    r = await client.get("/artifacts/legacy-ws/mine", headers=H("tok-alice"))
    assert r.status_code == 200


async def test_local_jwt_still_works_with_mesh_enabled(client, mesh):
    tok = make_token("svc", "svc-ws")
    r = await client.get("/artifacts/svc-ws", headers=H(tok))
    assert r.status_code == 200, r.text
    assert mesh.stub.calls == 0


# ── /auth/token delegation must never escalate ───────────────────────────


async def test_delegation_cannot_escalate(client, mesh):
    for body in (
        {"permissions": {"*": "a"}},
        {"workspace": LAB_WS, "permission": "a"},
        {"workspace": "not-mine", "permission": "r"},
    ):
        r = await client.post("/auth/token", json=body, headers=H("tok-alice"))
        assert r.status_code == 403, (body, r.text)


async def test_delegation_down_scopes_and_short_ttl(client, mesh):
    r = await client.post("/auth/token", json={"workspace": LAB_WS, "permission": "r",
                                              "expires_in": 10 ** 9}, headers=H("tok-alice"))
    assert r.status_code == 200, r.text
    assert r.json()["expires_in"] <= 86400
    tok = r.json()["token"]
    r = await client.post(f"/artifacts/{LAB_WS}", json={"alias": "nope", "manifest": {"name": "n"}}, headers=H(tok))
    assert r.status_code == 403
    # default (no explicit permission) is capped to what the caller holds (carol: r)
    r = await client.post("/auth/token", json={"workspace": LAB_WS}, headers=H("tok-carol"))
    assert r.status_code == 200, r.text


async def test_local_user_cannot_mint_wildcard(client):
    tok = make_token("plain", "plain-ws")
    r = await client.post("/auth/token", json={"permissions": {"*": "a"}}, headers=H(tok))
    assert r.status_code == 403


async def test_delegated_token_has_exactly_requested_rights(client, mesh):
    r = await client.post("/auth/token", json={"workspace": LAB_WS, "permission": "r"}, headers=H("tok-alice"))
    tok_ = r.json()["token"]
    who = (await client.get("/auth/whoami", headers=H(tok_))).json()
    assert who["workspaces"] == {LAB_WS: "r"}, who   # NOT also admin of ws-user-u-alice
    assert who["orgs"] == ["aicell-lab"]
    r = await client.post("/artifacts/ws-user-u-alice", json={"alias": "x", "manifest": {"name": "x"}}, headers=H(tok_))
    assert r.status_code == 403
