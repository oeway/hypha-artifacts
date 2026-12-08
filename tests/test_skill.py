"""SKILL.md / REFERENCE.md must stay in sync with the live API."""

import re

from fastapi.routing import APIRoute

from hypha_artifacts.skill import _HIDDEN, guide_endpoint_mentions, route_table
from tests.conftest import make_token


def _route_regexes(app):
    out = []
    for r in app.routes:
        if isinstance(r, APIRoute) and r.path not in _HIDDEN:
            pat = re.sub(r"\{[a-z_]+:path\}", ".+", r.path)
            pat = re.sub(r"\{[a-z_]+\}", "[^/]+", pat)
            out.append((r.methods, re.compile(f"^{pat}/?$")))
    return out


def _matches(app, method, path):
    return any((method is None or method in methods) and rx.match(path) for methods, rx in _route_regexes(app))


async def test_skill_md_served_with_frontmatter(client):
    r = await client.get("/SKILL.md")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert r.text.startswith("---\nname: hypha-artifacts\n")
    assert "server_url: http://test" in r.text


async def test_every_live_route_is_documented(app, client):
    md = (await client.get("/SKILL.md")).text
    ref = (await client.get("/REFERENCE.md")).text
    rows = route_table(app)
    assert len(rows) > 30
    for row in rows:
        line = f"| {','.join(row['methods'])} | `{row['path']}` |"
        assert line in md, f"SKILL.md table missing {line}"
        assert f"`{row['path']}`" in ref


async def test_guide_mentions_only_real_endpoints(app, client):
    md = (await client.get("/SKILL.md")).text
    guide = md.split("## 5. All endpoints")[0]
    mentions = guide_endpoint_mentions(guide)
    assert len(mentions) >= 4
    for method, path in mentions:
        assert _matches(app, method, path), f"guide mentions non-existent endpoint {method} {path}"


def _concrete(u):
    return re.sub(r"\{\{?[A-Za-z]+\}?\}|\$[A-Z]+|'\$WS'", "x", u).replace("'", "").strip('"')


async def test_example_urls_hit_real_routes(app, client):
    md = (await client.get("/SKILL.md")).text
    guide = md.split("## 5. All endpoints")[0]
    # curl examples: method-aware (default GET)
    curls = re.findall(r"curl -s(?:L)?(?:X ?(GET|POST|PUT|DELETE))?\s+\"?\$B(/[^\s\"?]*)", guide)
    assert len(curls) >= 20
    for method, u in curls:
        assert _matches(app, method or "GET", _concrete(u)), f"curl example hits no route: {method or 'GET'} {u}"
    # python examples
    py = re.findall(r"c\.(get|post|put|delete)\(f\"\{B\}(/[^\"?]*)", guide)
    assert len(py) >= 3
    for method, u in py:
        assert _matches(app, method.upper(), _concrete(u)), f"python example hits no route: {method} {u}"


async def test_body_keys_in_reference_come_from_handlers(client):
    ref = (await client.get("/REFERENCE.md")).text
    # spot-check generated body keys against known handler fields
    assert "`upload_id`" in ref and "`part_number`" in ref and "`parts`" in ref
    assert "`target_alias`" in ref and "`expires_in`" in ref


async def test_whoami(client):
    tok = make_token("me", "my-ws")
    r = await client.get("/auth/whoami", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    body = r.json()
    assert body["user_id"] == "me" and body["workspaces"]["my-ws"] == "rw"
    assert body["personal_workspace"] == "ws-user-me"
