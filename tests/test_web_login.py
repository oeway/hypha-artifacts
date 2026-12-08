"""Browser sign-in (device flow) and the landing page."""

import json

import httpx
import pytest
import pytest_asyncio

from hypha_artifacts import web_login
from hypha_artifacts.mesh_auth import MeshAccessConfig, MeshAuthenticator, set_mesh_authenticator
from tests.test_mesh_auth import MESH_USERS, MeshStub, tok

DEVICE_CODE = "dc-super-secret-0123456789"


class DeviceMesh(MeshStub):
    """Mesh stub that also speaks the device flow."""

    def __init__(self):
        super().__init__()
        self.state = "pending"          # pending | approved | denied | expired
        self.user = "tok-alice"
        self.begin_payloads = []
        self.return_origins = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/auth/device/begin":
            body = json.loads(request.content)
            self.begin_payloads.append(body)
            return httpx.Response(200, json={
                "device_code": DEVICE_CODE, "user_code": "ABCD-EFGH",
                "verification_uri": "https://mesh.test/device",
                "verification_uri_complete": "https://mesh.test/device?code=ABCD-EFGH",
                "interval": 5, "expires_in": 600})
        if path == "/auth/device/poll":
            assert json.loads(request.content) == {"device_code": DEVICE_CODE}
            if self.state == "pending":
                return httpx.Response(202, json={"error": "authorization_pending"})
            if self.state == "denied":
                return httpx.Response(403, json={"error": "access_denied"})
            if self.state == "expired":
                return httpx.Response(410, json={"error": "expired_token"})
            return httpx.Response(200, json={"access_token": tok(self.user), "refresh_token": "dvr_secret",
                                             "expires_in": 86400, "workspace_id": "w", "device_id": "d"})
        if path == "/health":
            return httpx.Response(200, json={"providerReturnOrigins": self.return_origins})
        return super().handler(request)


@pytest_asyncio.fixture
async def mesh():
    stub = DeviceMesh()
    cfg = MeshAccessConfig.from_dict({"auth_url": "https://mesh.test", "allowed_orgs": ["aicell-lab"],
                                      "org_workspaces": {"aicell-lab": {"lab": "rw"}}})
    transport = httpx.MockTransport(stub.handler)
    auth = MeshAuthenticator(cfg, transport=transport)
    set_mesh_authenticator(auth)
    web_login.TEST_TRANSPORT = transport
    web_login._return_origins_cache.update(at=0.0, origins=[])
    auth.stub = stub
    yield auth
    web_login.TEST_TRANSPORT = None
    set_mesh_authenticator(None)
    await auth.aclose()


async def test_device_code_never_reaches_the_page(client, mesh):
    r = await client.post("/ui/login/begin", json={"browser_id": "b-12345678"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["user_code"] == "ABCD-EFGH" and body["same_tab"] is False
    assert DEVICE_CODE not in r.text                       # not in the JSON
    cookie = r.headers["set-cookie"]
    assert DEVICE_CODE not in cookie                       # sealed, not plain
    assert "httponly" in cookie.lower() and "path=/ui/login" in cookie.lower()
    sent = mesh.stub.begin_payloads[0]
    assert sent["machine_id"] == "hart-web-b-12345678" and sent["permission"] == "read"
    assert sent["client_name"]


async def test_full_flow_pending_then_ok_drops_refresh_token(client, mesh):
    await client.post("/ui/login/begin", json={})
    r = await client.post("/ui/login/poll")
    assert r.json() == {"status": "pending"}
    mesh.stub.state = "approved"
    r = await client.post("/ui/login/poll")
    body = r.json()
    assert body["status"] == "ok"
    assert body["access_token"] == tok("tok-alice")
    assert "dvr_secret" not in r.text and "refresh" not in r.text
    assert body["user"]["workspaces"]["lab"] == "rw"
    # the token works on the API
    r2 = await client.get("/auth/whoami", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert r2.status_code == 200
    # single use: the sealed cookie is cleared
    r = await client.post("/ui/login/poll")
    assert r.json()["status"] == "expired"


async def test_non_member_told_at_signin(client, mesh):
    mesh.stub.user = "tok-bob"  # other-org
    mesh.stub.state = "approved"
    await client.post("/ui/login/begin", json={})
    r = await client.post("/ui/login/poll")
    assert r.json()["status"] == "forbidden" and "access_token" not in r.text


@pytest.mark.parametrize("state,expect", [("denied", "denied"), ("expired", "expired")])
async def test_denied_and_expired(client, mesh, state, expect):
    mesh.stub.state = state
    await client.post("/ui/login/begin", json={})
    assert (await client.post("/ui/login/poll")).json()["status"] == expect


async def test_forged_or_missing_cookie(client, mesh):
    assert (await client.post("/ui/login/poll")).json()["status"] == "expired"
    client.cookies.set("hart_login", "garbage", path="/ui/login")
    assert (await client.post("/ui/login/poll")).json()["status"] == "expired"


def test_seal_roundtrip_and_tamper():
    s = web_login.seal({"dc": "x", "exp": 9e12})
    assert web_login.unseal(s)["dc"] == "x"
    assert web_login.unseal(s[:-2] + ("A" if s[-1] != "A" else "B") + s[-1]) is None
    assert web_login.unseal(web_login.seal({"dc": "x", "exp": 1})) is None  # expired


async def test_same_tab_return_only_when_mesh_allows(client, mesh):
    mesh.stub.return_origins = ["http://test"]
    r = await client.post("/ui/login/begin", json={})
    assert r.json()["same_tab"] is True and "return_to=http%3A%2F%2Ftest" in r.json()["verification_url"]


async def test_login_disabled_without_mesh(client):
    assert (await client.post("/ui/login/begin", json={})).status_code == 404


async def test_root_negotiates_html_vs_skill(client, tmp_path, monkeypatch):
    # agents / curl get SKILL.md
    r = await client.get("/", headers={"accept": "*/*"})
    assert r.text.startswith("---\nname: hypha-artifacts")


async def test_root_serves_ui_with_strict_csp(database, s3_controller, tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<!doctype html><div id=root></div>")
    monkeypatch.setenv("UI_DIST_DIR", str(tmp_path))
    from hypha_artifacts.main import create_app
    app = create_app(database=database, s3_controller=s3_controller, config={"manage_schema": True})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/", headers={"accept": "text/html,application/xhtml+xml"})
        assert r.status_code == 200 and "id=root" in r.text
        csp = r.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-eval" not in csp
        r = await c.get("/", headers={"accept": "*/*"})
        assert r.text.startswith("---")
