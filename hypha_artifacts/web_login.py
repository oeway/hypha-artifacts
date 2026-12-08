"""Browser sign-in with hypha-mesh (RFC 8628 device authorization).

hypha-mesh has no OAuth server; a third-party site signs a person in with the device flow
(hypha-mesh docs/design/provider-integration.md §5a):

  1. POST <mesh>/auth/device/begin  → device_code (SECRET), user_code (shown), …
  2. the person approves on <mesh>/device?code=<user_code>
  3. POST <mesh>/auth/device/poll {device_code} → access_token (+ refresh_token)

The two-secret rule: the ``device_code`` completes the sign-in, so it must never reach the
browser's JS, URLs or history. We keep it in an AES-GCM-encrypted, HttpOnly cookie scoped to
/ui/login — opaque to the page, readable only by us, and valid on every replica (no shared
server-side store needed). The ``refresh_token`` is discarded: the browser session simply
re-signs-in after the 24 h access token expires (holding a rotating refresh secret in a
browser would be one more long-lived credential, and two holders unenrol the device).

The access token returned to the page is admitted exactly like any API bearer token
(MeshAuthenticator: org membership / allowlist), so a person who is not admitted is told so
at sign-in instead of after.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import time
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from hypha_artifacts.mesh_auth import get_mesh_authenticator

logger = logging.getLogger("hypha_artifacts.web_login")

LOGIN_COOKIE = "hart_login"
LOGIN_COOKIE_PATH = "/ui/login"
# On https the cookie is "__Host-hart_login" with Path=/ : the __Host- prefix makes browsers
# refuse it from any other host, so a user site on <x>.artifact.aicell.io cannot plant one
# (login CSRF). Plain http (local dev/tests) can't use the prefix.
HOST_LOGIN_COOKIE = "__Host-hart_login"


def _cookie(request) -> tuple:
    """(name, path) for the login cookie on this request."""
    return (HOST_LOGIN_COOKIE, "/") if _secure(request) else (LOGIN_COOKIE, LOGIN_COOKIE_PATH)
CLIENT_NAME = os.environ.get("UI_CLIENT_NAME", "AICell Artifacts (KTH)")
_BROWSER_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _key() -> bytes:
    secret = os.environ.get("JWT_SECRET", "")
    return hashlib.sha256(b"hypha-artifacts/ui-login/v1|" + secret.encode()).digest()


def seal(payload: dict) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    ct = AESGCM(_key()).encrypt(nonce, json.dumps(payload).encode(), LOGIN_COOKIE.encode())
    return base64.urlsafe_b64encode(nonce + ct).decode().rstrip("=")


def unseal(token: str) -> Optional[dict]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        data = json.loads(AESGCM(_key()).decrypt(raw[:12], raw[12:], LOGIN_COOKIE.encode()))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("exp", 0) < time.time():
        return None
    return data


def _secure(request: Request) -> bool:
    base = os.environ.get("PUBLIC_BASE_URL", "")
    return base.startswith("https://") or request.url.scheme == "https"


def _origin(request: Request) -> str:
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if base:
        return base
    return f"{request.url.scheme}://{request.headers.get('host', request.url.netloc)}"


_return_origins_cache: dict = {"at": 0.0, "origins": []}

# Tests inject a mock mesh here (the router is created inside create_app).
TEST_TRANSPORT: Optional[httpx.AsyncBaseTransport] = None


async def _return_allowed(client: httpx.AsyncClient, auth_url: str, origin: str) -> bool:
    """True if the mesh allow-lists our origin for `return_to` (else use the code flow)."""
    if time.time() - _return_origins_cache["at"] > 600:
        try:
            r = await client.get(f"{auth_url}/health", params={"diag": "1"})
            d = r.json()
            origins = d.get("providerReturnOrigins") or (d.get("diag") or {}).get("providerReturnOrigins") or []
            _return_origins_cache.update(at=time.time(), origins=list(origins))
        except Exception:
            _return_origins_cache.update(at=time.time(), origins=[])
    return origin in _return_origins_cache["origins"]


def create_login_router(transport: Optional[httpx.AsyncBaseTransport] = None) -> APIRouter:
    router = APIRouter()

    def _mesh():
        mesh = get_mesh_authenticator()
        if mesh is None:
            raise HTTPException(status_code=404, detail="hypha-mesh sign-in is not enabled on this server")
        return mesh

    @router.post("/ui/login/begin", include_in_schema=False)
    async def login_begin(request: Request):
        mesh = _mesh()
        try:
            body = await request.json()
        except Exception:
            body = {}
        browser_id = str(body.get("browser_id") or "")
        # A stable per-browser machine id makes repeated sign-ins UPDATE one device row on the
        # mesh instead of adding a new one each time.
        machine_id = f"hart-web-{browser_id}" if _BROWSER_ID.match(browser_id) else None
        origin = _origin(request)
        async with httpx.AsyncClient(timeout=15, transport=transport or TEST_TRANSPORT) as client:
            payload = {
                "client_name": CLIENT_NAME,
                "platform": "web",
                "hostname": origin.split("://", 1)[-1],
                "permission": "read",  # least privilege on the person's own mesh workspace
            }
            if machine_id:
                payload["machine_id"] = machine_id
            try:
                r = await client.post(f"{mesh.config.auth_url}/auth/device/begin", json=payload)
                data = r.json()
            except Exception as e:
                logger.warning("device/begin failed: %s", e)
                raise HTTPException(status_code=503, detail="Identity provider unreachable")
            if r.status_code != 200 or "device_code" not in data:
                raise HTTPException(status_code=503, detail="Identity provider refused to start sign-in")
            same_tab = await _return_allowed(client, mesh.config.auth_url, origin)

        url = data.get("verification_uri_complete") or f"{data.get('verification_uri')}?code={data.get('user_code')}"
        if same_tab:
            from urllib.parse import quote
            url += f"&return_to={quote(origin + '/?signin=1', safe='')}"
        expires_in = int(data.get("expires_in") or 600)
        resp = JSONResponse({
            "user_code": data.get("user_code"),
            "verification_url": url,
            "interval": int(data.get("interval") or 5),
            "expires_in": expires_in,
            "same_tab": same_tab,
        })
        name, path = _cookie(request)
        resp.set_cookie(
            name, seal({"dc": data["device_code"], "exp": time.time() + expires_in}),
            max_age=expires_in, path=path, httponly=True,
            secure=_secure(request), samesite="strict",
        )
        return resp

    @router.post("/ui/login/poll", include_in_schema=False)
    async def login_poll(request: Request):
        mesh = _mesh()
        name, path = _cookie(request)
        sealed = request.cookies.get(name)
        state = unseal(sealed) if sealed else None
        if not state:
            return _done({"status": "expired"}, request)
        async with httpx.AsyncClient(timeout=15, transport=transport or TEST_TRANSPORT) as client:
            try:
                r = await client.post(f"{mesh.config.auth_url}/auth/device/poll",
                                      json={"device_code": state["dc"]})
                data = r.json()
            except Exception as e:
                logger.warning("device/poll failed: %s", e)
                return JSONResponse({"status": "pending"})  # transient: keep polling
        if r.status_code == 200 and data.get("access_token"):
            token = data["access_token"]  # refresh_token deliberately dropped (see module doc)
            try:
                user = await mesh.authenticate(token)
            except HTTPException as e:
                return _done({"status": "forbidden" if e.status_code == 403 else "denied", "detail": e.detail}, request)
            ws = (user.scope.workspaces if user.scope else {}) or {}
            return _done({
                "status": "ok",
                "access_token": token,
                "expires_in": int(data.get("expires_in") or 86400),
                "user": {
                    "user_id": user.id,
                    "orgs": list(user.orgs or []),
                    "personal_workspace": user.get_workspace(),
                    "workspaces": {w: p.value for w, p in ws.items()},
                },
            }, request)
        err = data.get("error") if isinstance(data, dict) else None
        if err in ("authorization_pending", "slow_down"):
            return JSONResponse({"status": "pending"})
        if err == "expired_token":
            return _done({"status": "expired"}, request)
        # access_denied and anything unrecognised = denied (never spin forever)
        return _done({"status": "denied", "detail": (data or {}).get("error_description") or err}, request)

    def _done(body: dict, request: Request) -> JSONResponse:
        resp = JSONResponse(body)
        name, path = _cookie(request)
        resp.delete_cookie(name, path=path, secure=_secure(request), httponly=True, samesite="strict")
        return resp

    return router
