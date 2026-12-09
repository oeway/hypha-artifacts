"""Revocable agent keys: every delegated key is registered; revoking it stops it everywhere."""

import time

import pytest

from hypha_artifacts import keys as keymod
from tests.conftest import make_token


def H(t):
    return {"Authorization": f"Bearer {t}"}


async def _mint(client, owner, **body):
    r = await client.post("/auth/token", json={"workspace": "kws", "permission": "r", **body}, headers=H(owner))
    assert r.status_code == 200, r.text
    return r.json()


async def test_mint_registers_and_lists_without_secret(client):
    owner = make_token("kowner", "kws")
    k = await _mint(client, owner, name="my notebook agent")
    assert len(k["key_id"]) == 32
    keys = (await client.get("/auth/keys", headers=H(owner))).json()
    assert [x["id"] for x in keys] == [k["key_id"]]
    assert keys[0]["name"] == "my notebook agent" and keys[0]["workspaces"] == {"kws": "r"}
    assert k["token"] not in str(keys)  # the secret is never stored/listed
    assert (await client.get("/auth/whoami", headers=H(k["token"]))).status_code == 200


async def test_revoke_one_key_takes_effect(client):
    owner = make_token("kowner2", "kws")
    a, b = await _mint(client, owner), await _mint(client, owner)
    r = await client.delete(f"/auth/keys/{a['key_id']}", headers=H(owner))
    assert r.status_code == 200
    assert (await client.get("/auth/whoami", headers=H(a["token"]))).status_code == 401
    assert (await client.get("/auth/whoami", headers=H(b["token"]))).status_code == 200
    assert (await client.delete(f"/auth/keys/{a['key_id']}", headers=H(owner))).status_code == 404


async def test_revoke_all(client):
    owner = make_token("kowner3", "kws")
    ks = [await _mint(client, owner) for _ in range(3)]
    r = await client.post("/auth/keys/revoke-all", headers=H(owner))
    assert r.json()["revoked"] == 3
    for k in ks:
        assert (await client.get("/auth/whoami", headers=H(k["token"]))).status_code == 401


async def test_cannot_revoke_someone_elses_key(client):
    alice, bob = make_token("kalice", "kws"), make_token("kbob", "kws")
    k = await _mint(client, alice)
    assert (await client.delete(f"/auth/keys/{k['key_id']}", headers=H(bob))).status_code == 404
    assert (await client.get("/auth/whoami", headers=H(k["token"]))).status_code == 200
    assert (await client.get("/auth/keys", headers=H(bob))).json() == []


async def test_agent_keys_cannot_manage_keys(client):
    owner = make_token("kowner4", "kws")
    k = await _mint(client, owner)
    assert (await client.get("/auth/keys", headers=H(k["token"]))).status_code == 403
    assert (await client.post("/auth/keys/revoke-all", headers=H(k["token"]))).status_code == 403


async def test_revocation_seen_by_another_replica_within_ttl(client, s3_controller):
    """A second process has its own cache: it sees the revocation once its entry expires."""
    owner = make_token("kowner5", "kws")
    k = await _mint(client, owner)
    other = keymod.KeyRegistry(s3_controller, ttl=0.2)  # "replica B"
    from hypha_artifacts.auth import decode_token
    user = decode_token(k["token"])
    assert await other.is_active(user.id, user.key_id)
    await client.delete(f"/auth/keys/{k['key_id']}", headers=H(owner))
    assert await other.is_active(user.id, user.key_id)  # cached
    time.sleep(0.25)
    assert not await other.is_active(user.id, user.key_id)


async def test_legacy_delegated_key_without_id_refused(client):
    from hypha_artifacts.auth import generate_token
    from tests.conftest import make_user
    legacy = generate_token(make_user("kold", "kws"), expires_in=600, exact=True)  # no jti
    r = await client.get("/auth/whoami", headers=H(legacy))
    assert r.status_code == 401 and "new one" in r.text


async def test_registry_outage_fails_closed(client, monkeypatch):
    owner = make_token("kowner6", "kws")
    k = await _mint(client, owner)
    reg = keymod.get_key_registry()
    reg._cache.clear()

    class Boom:
        async def __aenter__(self):
            raise ConnectionError("s3 down")

        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(reg.s3, "_get_client", lambda *a, **kw: Boom())
    assert (await client.get("/auth/whoami", headers=H(k["token"]))).status_code == 503


async def test_expired_records_are_garbage_collected(client):
    owner = make_token("kowner7", "kws")
    k = await _mint(client, owner, expires_in=1)
    time.sleep(1.2)
    assert (await client.get("/auth/keys", headers=H(owner))).json() == []
