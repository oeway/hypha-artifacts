"""End-to-end git-storage tests through the HTTP routes: branches, versions, PRs, merges
(fast-forward, 3-way, conflict), diff, and the hypha-compatible S3 layout."""

import re
import uuid

import httpx
import pytest

WS = "git-more-ws"
H = {"Authorization": "Bearer test-admin-token"}


def _base(alias):
    return f"/artifacts/{WS}/{alias}/git"


async def _new_repo(client, alias=None):
    alias = alias or f"g-{uuid.uuid4().hex[:8]}"
    r = await client.post(f"/artifacts/{WS}", json={
        "alias": alias, "manifest": {"name": alias}, "config": {"storage": "git"},
    }, headers=H)
    assert r.status_code == 200, r.text
    return alias, r.json()


async def _put(client, alias, path, data: bytes, branch=None):
    params = {"branch": branch} if branch else None
    r = await client.put(f"{_base(alias)}/files/{path}", content=data, params=params, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


async def _commit(client, alias, message, branch=None):
    body = {"message": message}
    if branch:
        body["branch"] = branch
    r = await client.post(f"{_base(alias)}/commit", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


async def _read(client, alias, path, version=None):
    params = {"version": version} if version else None
    return await client.get(f"{_base(alias)}/files/{path}", params=params, headers=H)


async def _branches(client, alias):
    r = await client.get(f"{_base(alias)}/branches", headers=H)
    assert r.status_code == 200, r.text
    return {b["name"]: b for b in r.json()}


async def _branch(client, alias, name, source=None):
    body = {"branch": name}
    if source:
        body["source"] = source
    r = await client.post(f"{_base(alias)}/branches", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


async def _pr(client, alias, title, source, target=None, description=""):
    body = {"title": title, "source_branch": source, "description": description}
    if target:
        body["target_branch"] = target
    r = await client.post(f"{_base(alias)}/prs", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


async def _repo_with_base(client):
    """main has a.txt='base-a', shared.txt='base'; returns (alias, base commit sha)."""
    alias, _ = await _new_repo(client)
    await _put(client, alias, "a.txt", b"base-a")
    await _put(client, alias, "shared.txt", b"base")
    c = await _commit(client, alias, "base")
    return alias, c["sha"]


# ── Layout ────────────────────────────────────────────────────────────────

async def test_repo_lives_at_hypha_layout(client, s3_controller):
    alias, art = await _new_repo(client)
    await _put(client, alias, "x.txt", b"x")
    await _commit(client, alias, "init")
    internal_id = art["_id"]
    prefix = f"{WS}/artifacts/{internal_id}/.git/"
    async with s3_controller._get_client() as c:
        resp = await c.list_objects_v2(Bucket=s3_controller.config.bucket, Prefix=prefix)
    keys = [o["Key"] for o in resp.get("Contents", [])]
    assert keys, f"no git objects under {prefix}"
    assert f"{prefix}HEAD" in keys
    assert f"{prefix}refs/heads/main" in keys
    assert any(k.startswith(f"{prefix}objects/") for k in keys)
    # staging cleaned up after commit
    async with s3_controller._get_client() as c:
        staged = await c.list_objects_v2(Bucket=s3_controller.config.bucket,
                                          Prefix=f"{WS}/artifacts/{internal_id}/staging/")
    assert staged.get("Contents", []) == []


# ── Files / versions ─────────────────────────────────────────────────────

async def test_read_by_branch_sha_and_latest(client):
    alias, sha1 = await _repo_with_base(client)
    await _put(client, alias, "a.txt", b"second-a")
    c2 = await _commit(client, alias, "second")
    assert c2["version"] == "v2"  # v0 = creation, v1 = first commit
    assert c2["sha"] != sha1 and re.fullmatch(r"[0-9a-f]{40}", c2["sha"])

    assert (await _read(client, alias, "a.txt")).content == b"second-a"
    assert (await _read(client, alias, "a.txt", "latest")).content == b"second-a"
    assert (await _read(client, alias, "a.txt", "main")).content == b"second-a"
    r = await _read(client, alias, "a.txt", sha1)
    assert r.status_code == 200 and r.content == b"base-a"
    # unchanged file carried over into the new commit's tree
    assert (await _read(client, alias, "shared.txt", c2["sha"])).content == b"base"

    r = await _read(client, alias, "a.txt", "nope")  # < 7 chars: not tried as a sha
    assert r.status_code == 400 and "Cannot resolve" in r.text
    r = await _read(client, alias, "missing.txt")
    assert r.status_code == 404


async def test_commit_version_names_recorded(client):
    alias, sha1 = await _repo_with_base(client)
    await _put(client, alias, "a.txt", b"tagged")
    c = await _commit(client, alias, "named")
    r = await client.post(f"{_base(alias)}/commit", json={"message": "x"}, headers=H)
    assert r.status_code == 400 and "No staged changes" in r.text
    art = (await client.get(f"/artifacts/{WS}/{alias}", headers=H)).json()
    assert [v["version"] for v in art["versions"]] == ["v0", "v1", "v2"]
    assert [v["comment"] for v in art["versions"]] == ["Initial version", "base", "named"]
    assert art["file_count"] == 2
    assert not art.get("staging")


async def test_version_sha_matches_commit_sha(client):
    alias, sha1 = await _repo_with_base(client)
    art = (await client.get(f"/artifacts/{WS}/{alias}", headers=H)).json()
    assert art["versions"][-1]["sha"] == sha1


async def test_unknown_long_version_is_400(app, client):
    alias, _ = await _repo_with_base(client)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                 base_url="http://test") as c:
        r = await c.get(f"{_base(alias)}/files/a.txt", params={"version": "no-such-ref"}, headers=H)
        assert r.status_code == 400, r.text
        r = await c.post(f"{_base(alias)}/diff", json={"base": "main", "head": "no-such-ref"}, headers=H)
        assert r.status_code == 400, r.text


async def test_read_by_recorded_version_name(client):
    """The version name a git commit returns (e.g. "v1") can be used to read that state."""
    alias, _ = await _new_repo(client)
    await _put(client, alias, "a.txt", b"base-a")
    c1 = await _commit(client, alias, "base")
    await _put(client, alias, "a.txt", b"changed")
    c2 = await _commit(client, alias, "change")
    assert c1["version"] != c2["version"]
    r = await _read(client, alias, "a.txt", c1["version"])
    assert r.status_code == 200 and r.content == b"base-a"
    r = await _read(client, alias, "a.txt", c2["version"])
    assert r.status_code == 200 and r.content == b"changed"
    # the artifact's initial "v0" (created with the empty repo) has no commit -> clean 400
    assert (await _read(client, alias, "a.txt", "v0")).status_code == 400


async def test_list_git_files_paths_and_versions(client):
    alias, _ = await _new_repo(client)
    for p, d in [("top.txt", b"t"), ("dir/one.txt", b"11"), ("dir/sub/two.txt", b"222")]:
        await _put(client, alias, p, d)
    c1 = await _commit(client, alias, "tree")

    root = (await client.get(f"{_base(alias)}/files", headers=H)).json()
    by_name = {e["name"]: e for e in root}
    assert set(by_name) == {"top.txt", "dir"}
    assert by_name["top.txt"]["type"] == "blob" and by_name["top.txt"]["size"] == 1
    assert by_name["dir"]["type"] == "tree"

    d = (await client.get(f"{_base(alias)}/files", params={"path": "dir"}, headers=H)).json()
    assert {e["name"]: e["type"] for e in d} == {"one.txt": "blob", "sub": "tree"}
    sub = (await client.get(f"{_base(alias)}/files", params={"path": "dir/sub"}, headers=H)).json()
    assert [(e["name"], e["size"]) for e in sub] == [("two.txt", 3)]

    await _put(client, alias, "dir/new.txt", b"n")
    await _commit(client, alias, "more")
    now = (await client.get(f"{_base(alias)}/files", params={"path": "dir"}, headers=H)).json()
    assert {e["name"] for e in now} == {"one.txt", "sub", "new.txt"}
    old = (await client.get(f"{_base(alias)}/files",
                            params={"path": "dir", "version": c1["sha"]}, headers=H)).json()
    assert {e["name"] for e in old} == {"one.txt", "sub"}


async def test_list_git_files_trailing_slash(client):
    alias, _ = await _repo_with_base(client)
    r = await client.get(f"{_base(alias)}/files/", headers=H)
    assert r.status_code == 200, r.text
    assert {e["name"] for e in r.json()} == {"a.txt", "shared.txt"}


async def test_list_empty_repo_and_bad_path(client):
    alias, _ = await _new_repo(client)
    r = await client.get(f"{_base(alias)}/files", headers=H)
    assert r.status_code == 200 and r.json() == []
    r = await _read(client, alias, "x.txt")
    assert r.status_code == 400 and "No commits" in r.text
    r = await client.post(f"{_base(alias)}/branches", json={"branch": "f"}, headers=H)
    assert r.status_code == 400 and "empty" in r.text


async def test_git_path_traversal_rejected(client):
    alias, _ = await _new_repo(client)
    r = await client.put(f"{_base(alias)}/files/a/../../etc", content=b"x", headers=H)
    assert r.status_code in (400, 404)
    r = await client.put(f"{_base(alias)}/files/x.txt", content=b"x",
                         params={"branch": "bad..name"}, headers=H)
    assert r.status_code == 400


async def test_git_requires_write_permission(client):
    from tests.conftest import make_token
    alias, _ = await _repo_with_base(client)
    other = {"Authorization": f"Bearer {make_token('outsider', 'other-ws')}"}
    r = await client.put(f"{_base(alias)}/files/x.txt", content=b"x", headers=other)
    assert r.status_code == 403
    r = await client.post(f"{_base(alias)}/branches", json={"branch": "evil"}, headers=other)
    assert r.status_code == 403
    assert "evil" not in await _branches(client, alias)


# ── Branches ─────────────────────────────────────────────────────────────

async def test_branch_create_from_source_and_isolation(client):
    alias, sha1 = await _repo_with_base(client)
    await _put(client, alias, "a.txt", b"main-2")
    c2 = await _commit(client, alias, "main 2")

    old = await _branch(client, alias, "from-old", source=sha1)
    assert old == {"branch": "from-old", "sha": sha1}
    frm = await _branch(client, alias, "from-main", source="main")
    assert frm["sha"] == c2["sha"]
    head = await _branch(client, alias, "from-head")
    assert head["sha"] == c2["sha"]

    br = await _branches(client, alias)
    assert set(br) == {"main", "from-old", "from-main", "from-head"}
    assert br["main"]["default"] is True and br["from-old"]["default"] is False
    assert br["from-old"]["sha"] == sha1

    assert (await _read(client, alias, "a.txt", "from-old")).content == b"base-a"

    # Commit on a branch does not touch main
    await _put(client, alias, "feat.txt", b"feat", branch="from-main")
    fc = await _commit(client, alias, "feat", branch="from-main")
    assert fc["branch"] == "from-main"
    assert (await _read(client, alias, "feat.txt", "from-main")).content == b"feat"
    assert (await _read(client, alias, "feat.txt", "main")).status_code == 404
    br = await _branches(client, alias)
    assert br["main"]["sha"] == c2["sha"] and br["from-main"]["sha"] == fc["sha"]


async def test_branch_staging_is_per_branch(client):
    alias, _ = await _repo_with_base(client)
    await _branch(client, alias, "dev")
    await _put(client, alias, "only-dev.txt", b"d", branch="dev")
    r = await client.post(f"{_base(alias)}/commit", json={"message": "m"}, headers=H)
    assert r.status_code == 400 and "branch 'main'" in r.text
    c = await _commit(client, alias, "dev", branch="dev")
    assert c["files"] == ["only-dev.txt"]


async def test_branch_delete_rules(client):
    alias, _ = await _repo_with_base(client)
    await _branch(client, alias, "tmp")
    r = await client.post(f"{_base(alias)}/branches", json={"branch": "tmp"}, headers=H)
    assert r.status_code == 400 and "already exists" in r.text
    r = await client.post(f"{_base(alias)}/branches", json={"branch": "x", "source": "nope"}, headers=H)
    assert r.status_code == 400

    r = await client.delete(f"{_base(alias)}/branches/main", headers=H)
    assert r.status_code == 400 and "default branch" in r.text
    r = await client.delete(f"{_base(alias)}/branches/ghost", headers=H)
    assert r.status_code == 400 and "does not exist" in r.text
    r = await client.delete(f"{_base(alias)}/branches/tmp", headers=H)
    assert r.json() == {"status": "deleted", "branch": "tmp"}
    assert set(await _branches(client, alias)) == {"main"}
    assert (await _read(client, alias, "a.txt", "tmp")).status_code == 400


async def test_custom_default_branch(client):
    alias = f"g-{uuid.uuid4().hex[:8]}"
    r = await client.post(f"/artifacts/{WS}", json={
        "alias": alias, "manifest": {"name": "t"},
        "config": {"storage": "git", "git_default_branch": "trunk"},
    }, headers=H)
    assert r.status_code == 200, r.text
    await _put(client, alias, "f.txt", b"t")
    c = await _commit(client, alias, "init")
    assert c["branch"] == "trunk"
    br = await _branches(client, alias)
    assert br["trunk"]["default"] is True and br["trunk"]["sha"] == c["sha"]
    r = await client.delete(f"{_base(alias)}/branches/trunk", headers=H)
    assert r.status_code == 400


async def test_second_commit_on_branch_is_kept(client):
    alias, _ = await _repo_with_base(client)
    await _branch(client, alias, "feat")
    await _put(client, alias, "f1.txt", b"1", branch="feat")
    c1 = await _commit(client, alias, "f1", branch="feat")
    await _put(client, alias, "f2.txt", b"2", branch="feat")
    c2 = await _commit(client, alias, "f2", branch="feat")
    br = await _branches(client, alias)
    assert br["feat"]["sha"] == c2["sha"] != c1["sha"]
    assert (await _read(client, alias, "f2.txt", "feat")).content == b"2"


# ── Pull requests ────────────────────────────────────────────────────────

async def test_pr_crud_list_filter_review(client):
    alias, _ = await _repo_with_base(client)
    for b in ("f1", "f2", "f3"):
        await _branch(client, alias, b)

    p1 = await _pr(client, alias, "one", "f1", description="d1")
    p2 = await _pr(client, alias, "two", "f2")
    p3 = await _pr(client, alias, "three", "f3", target="f1")
    assert [p1["pr_number"], p2["pr_number"], p3["pr_number"]] == [1, 2, 3]
    assert p1["target_branch"] == "main" and p3["target_branch"] == "f1"
    assert p1["created_by"] and p1["reviews"] == [] and p1["merge_sha"] is None

    # validation
    for body, msg in [
        ({"title": "x", "source_branch": "main"}, "must differ"),
        ({"title": "x", "source_branch": "ghost"}, "does not exist"),
        ({"title": "x", "source_branch": "f1", "target_branch": "ghost"}, "does not exist"),
    ]:
        r = await client.post(f"{_base(alias)}/prs", json=body, headers=H)
        assert r.status_code == 400 and msg in r.text, (body, r.text)

    # update
    r = await client.put(f"{_base(alias)}/prs/1", json={"title": "one!", "description": ""}, headers=H)
    assert r.status_code == 200 and r.json()["title"] == "one!" and r.json()["description"] == ""
    r = await client.put(f"{_base(alias)}/prs/1", json={"description": "kept title"}, headers=H)
    assert r.json()["title"] == "one!" and r.json()["description"] == "kept title"
    assert (await client.put(f"{_base(alias)}/prs/99", json={"title": "x"}, headers=H)).status_code == 404

    # reviews
    r = await client.post(f"{_base(alias)}/prs/2/reviews", json={"verdict": "request_changes",
                                                                  "comment": "nope"}, headers=H)
    assert r.status_code == 200 and r.json()["verdict"] == "request_changes"
    await client.post(f"{_base(alias)}/prs/2/reviews", json={"verdict": "comment"}, headers=H)
    r = await client.post(f"{_base(alias)}/prs/2/reviews", json={"verdict": "lgtm"}, headers=H)
    assert r.status_code == 400 and "Invalid verdict" in r.text
    assert (await client.post(f"{_base(alias)}/prs/42/reviews", json={"verdict": "approve"},
                              headers=H)).status_code == 404
    pr2 = (await client.get(f"{_base(alias)}/prs/2", headers=H)).json()
    assert [rv["verdict"] for rv in pr2["reviews"]] == ["request_changes", "comment"]
    assert pr2["reviews"][0]["comment"] == "nope"

    # close
    r = await client.post(f"{_base(alias)}/prs/3/close", json={"comment": "dup"}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "closed"
    assert r.json()["close_comment"] == "dup" and r.json()["closed_at"]
    for path, body in [("close", {}), ("reviews", {"verdict": "approve"}), ("merge", {})]:
        r = await client.post(f"{_base(alias)}/prs/3/{path}", json=body, headers=H)
        assert r.status_code == 400 and "not open" in r.text, path
    r = await client.put(f"{_base(alias)}/prs/3", json={"title": "z"}, headers=H)
    assert r.status_code == 400

    # list + status filter + paging
    allp = (await client.get(f"{_base(alias)}/prs", headers=H)).json()
    assert sorted(p["pr_number"] for p in allp) == [1, 2, 3]
    opn = (await client.get(f"{_base(alias)}/prs", params={"status": "open"}, headers=H)).json()
    assert sorted(p["pr_number"] for p in opn) == [1, 2]
    cl = (await client.get(f"{_base(alias)}/prs", params={"status": "closed"}, headers=H)).json()
    assert [p["pr_number"] for p in cl] == [3]
    assert (await client.get(f"{_base(alias)}/prs", params={"status": "merged"}, headers=H)).json() == []
    page = (await client.get(f"{_base(alias)}/prs", params={"limit": 2, "offset": 1}, headers=H)).json()
    assert len(page) == 2
    assert (await client.get(f"{_base(alias)}/prs/77", headers=H)).status_code == 404


async def test_merge_fast_forward_and_delete_branch(client):
    alias, base_sha = await _repo_with_base(client)
    await _branch(client, alias, "feature")
    await _put(client, alias, "new.txt", b"feature code", branch="feature")
    fc = await _commit(client, alias, "feat", branch="feature")
    await _pr(client, alias, "ff", "feature")

    r = await client.post(f"{_base(alias)}/prs/1/merge",
                          json={"strategy": "fast-forward", "delete_branch": True}, headers=H)
    assert r.status_code == 200, r.text
    res = r.json()
    assert res == {"status": "merged", "merge_sha": fc["sha"], "merge_type": "fast-forward",
                   "source_branch_deleted": True}
    br = await _branches(client, alias)
    assert set(br) == {"main"} and br["main"]["sha"] == fc["sha"]
    assert (await _read(client, alias, "new.txt", "main")).content == b"feature code"
    pr = (await client.get(f"{_base(alias)}/prs/1", headers=H)).json()
    assert pr["status"] == "merged" and pr["merge_sha"] == fc["sha"]
    assert pr["merge_type"] == "fast-forward" and pr["merged_at"]
    merged = (await client.get(f"{_base(alias)}/prs", params={"status": "merged"}, headers=H)).json()
    assert [p["pr_number"] for p in merged] == [1]


async def test_merge_up_to_date(client):
    alias, base_sha = await _repo_with_base(client)
    await _branch(client, alias, "same")
    await _pr(client, alias, "noop", "same")
    r = await client.post(f"{_base(alias)}/prs/1/merge", json={}, headers=H)
    assert r.json()["merge_sha"] == base_sha and r.json()["merge_type"] == "fast-forward"
    assert r.json()["source_branch_deleted"] is False
    assert "same" in await _branches(client, alias)


async def _diverged(client):
    """main: a.txt changed; feature: b.txt added. Non-conflicting divergence."""
    alias, base_sha = await _repo_with_base(client)
    await _branch(client, alias, "feature")
    await _put(client, alias, "b.txt", b"feature-b", branch="feature")
    fc = await _commit(client, alias, "feat b", branch="feature")
    await _put(client, alias, "a.txt", b"main-a")
    mc = await _commit(client, alias, "main a")
    return alias, base_sha, fc["sha"], mc["sha"]


async def test_merge_three_way_auto(client):
    alias, base_sha, fsha, msha = await _diverged(client)
    await _pr(client, alias, "3way", "feature")
    r = await client.post(f"{_base(alias)}/prs/1/merge",
                          json={"strategy": "fast-forward"}, headers=H)
    assert r.status_code == 400 and "Fast-forward not possible" in r.text
    assert (await _branches(client, alias))["main"]["sha"] == msha

    r = await client.post(f"{_base(alias)}/prs/1/merge",
                          json={"strategy": "auto", "comment": "custom merge msg"}, headers=H)
    res = r.json()
    assert res["status"] == "merged" and res["merge_type"] == "merge"
    assert res["merge_sha"] not in (fsha, msha)
    main = (await _branches(client, alias))["main"]["sha"]
    assert main == res["merge_sha"]
    assert (await _read(client, alias, "a.txt", "main")).content == b"main-a"
    assert (await _read(client, alias, "b.txt", "main")).content == b"feature-b"
    assert (await _read(client, alias, "shared.txt", "main")).content == b"base"
    # both parents' content still reachable by sha
    assert (await _read(client, alias, "a.txt", fsha)).content == b"base-a"


async def test_merge_strategy_merge_on_ff_possible(client):
    alias, _ = await _repo_with_base(client)
    await _branch(client, alias, "feature")
    await _put(client, alias, "deep/n/x.txt", b"x", branch="feature")
    fc = await _commit(client, alias, "deep", branch="feature")
    await _pr(client, alias, "m", "feature")
    r = await client.post(f"{_base(alias)}/prs/1/merge", json={"strategy": "merge"}, headers=H)
    res = r.json()
    assert res["merge_type"] == "merge" and res["merge_sha"] != fc["sha"]
    assert (await _read(client, alias, "deep/n/x.txt", "main")).content == b"x"
    lst = (await client.get(f"{_base(alias)}/files", params={"path": "deep/n"}, headers=H)).json()
    assert [e["name"] for e in lst] == ["x.txt"]


async def test_merge_conflict_leaves_target_unchanged(client):
    alias, base_sha = await _repo_with_base(client)
    await _branch(client, alias, "feature")
    await _put(client, alias, "shared.txt", b"feature version", branch="feature")
    await _put(client, alias, "clean.txt", b"ok", branch="feature")
    await _commit(client, alias, "feat edit", branch="feature")
    await _put(client, alias, "shared.txt", b"main version")
    mc = await _commit(client, alias, "main edit")
    await _pr(client, alias, "conflicting", "feature")

    r = await client.post(f"{_base(alias)}/prs/1/merge", json={"strategy": "auto"}, headers=H)
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["status"] == "conflict"
    assert [c["path"] for c in res["conflicts"]] == ["shared.txt"]
    c = res["conflicts"][0]
    assert c["base_sha"] and c["ours_sha"] and c["theirs_sha"]
    assert len({c["base_sha"], c["ours_sha"], c["theirs_sha"]}) == 3

    assert (await _branches(client, alias))["main"]["sha"] == mc["sha"]
    assert (await _read(client, alias, "shared.txt", "main")).content == b"main version"
    assert (await _read(client, alias, "clean.txt", "main")).status_code == 404
    pr = (await client.get(f"{_base(alias)}/prs/1", headers=H)).json()
    assert pr["status"] == "open" and pr["merge_sha"] is None

    # close then merge refused
    await client.post(f"{_base(alias)}/prs/1/close", json={}, headers=H)
    r = await client.post(f"{_base(alias)}/prs/1/merge", json={}, headers=H)
    assert r.status_code == 400 and "not open" in r.text


async def test_merge_conflict_add_add(client):
    alias, _ = await _repo_with_base(client)
    await _branch(client, alias, "feature")
    await _put(client, alias, "both.txt", b"from feature", branch="feature")
    await _put(client, alias, "same.txt", b"identical", branch="feature")
    await _commit(client, alias, "f", branch="feature")
    await _put(client, alias, "both.txt", b"from main")
    await _put(client, alias, "same.txt", b"identical")
    await _commit(client, alias, "m")
    await _pr(client, alias, "addadd", "feature")
    res = (await client.post(f"{_base(alias)}/prs/1/merge", json={}, headers=H)).json()
    assert res["status"] == "conflict"
    assert [(c["path"], c["base_sha"]) for c in res["conflicts"]] == [("both.txt", None)]


async def test_merge_requires_commit_permission(client):
    from tests.conftest import make_token
    alias, _ = await _repo_with_base(client)
    await _branch(client, alias, "feature")
    await _pr(client, alias, "p", "feature")
    other = {"Authorization": f"Bearer {make_token('outsider', 'other-ws')}"}
    r = await client.post(f"{_base(alias)}/prs/1/merge", json={}, headers=other)
    assert r.status_code == 403
    r = await client.post(f"{_base(alias)}/prs/1/close", json={}, headers=other)
    assert r.status_code == 403


# ── Diff ─────────────────────────────────────────────────────────────────

async def test_diff_added_modified_deleted(client):
    alias, base_sha, fsha, msha = await _diverged(client)
    r = await client.post(f"{_base(alias)}/diff", json={"base": "main", "head": "feature"}, headers=H)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["base_sha"] == msha and d["head_sha"] == fsha
    status = {f["path"]: f["status"] for f in d["files"]}
    # feature adds b.txt; feature's a.txt is the old base value vs main's modified one
    assert status == {"b.txt": "added", "a.txt": "modified"}
    assert d["stats"] == {"files_changed": 2, "additions": 1, "deletions": 0, "modifications": 1}
    files = {f["path"]: f for f in d["files"]}
    assert files["b.txt"]["new_size"] == len(b"feature-b") and files["b.txt"]["old_sha"] is None
    assert files["a.txt"]["old_size"] == len(b"main-a") and files["a.txt"]["new_size"] == len(b"base-a")
    assert "new_content" not in files["a.txt"]

    # reversed: b.txt is deleted
    d = (await client.post(f"{_base(alias)}/diff", json={"base": "feature", "head": msha},
                           headers=H)).json()
    assert {f["path"]: f["status"] for f in d["files"]} == {"b.txt": "deleted", "a.txt": "modified"}
    assert d["stats"]["deletions"] == 1
    deleted = next(f for f in d["files"] if f["path"] == "b.txt")
    assert deleted["new_sha"] is None and deleted["old_size"] == len(b"feature-b")

    # identical
    d = (await client.post(f"{_base(alias)}/diff", json={"base": base_sha, "head": base_sha},
                           headers=H)).json()
    assert d["files"] == [] and d["stats"]["files_changed"] == 0

    r = await client.post(f"{_base(alias)}/diff", json={"base": "main", "head": "ghost"}, headers=H)
    assert r.status_code == 400
    r = await client.post(f"{_base(alias)}/diff", json={"base": "main"}, headers=H)
    assert r.status_code in (400, 404, 422)


async def test_diff_include_content(client):
    alias, _, _, _ = await _diverged(client)
    r = await client.post(f"{_base(alias)}/diff",
                          json={"base": "main", "head": "feature", "include_content": True},
                          headers=H)
    assert r.status_code == 200, r.text
    files = {f["path"]: f for f in r.json()["files"]}
    assert files["b.txt"]["new_content"] == "feature-b" and files["b.txt"]["old_content"] is None
    assert files["a.txt"]["old_content"] == "main-a" and files["a.txt"]["new_content"] == "base-a"
    d = (await client.post(f"{_base(alias)}/diff",
                           json={"base": "feature", "head": "main", "include_content": True},
                           headers=H)).json()
    gone = next(f for f in d["files"] if f["path"] == "b.txt")
    assert gone["status"] == "deleted" and gone["old_content"] == "feature-b" and gone["new_content"] is None


async def test_diff_include_content_binary(client):
    alias, _ = await _repo_with_base(client)
    await _branch(client, alias, "bin")
    await _put(client, alias, "img.bin", b"\x89PNG\xff\xfe\x00", branch="bin")
    await _commit(client, alias, "bin", branch="bin")
    r = await client.post(f"{_base(alias)}/diff",
                          json={"base": "main", "head": "bin", "include_content": True}, headers=H)
    assert r.status_code == 200, r.text


async def test_git_endpoints_on_missing_and_non_git_artifact(client):
    r = await client.get(f"/artifacts/{WS}/does-not-exist/git/branches", headers=H)
    assert r.status_code == 404
    await client.post(f"/artifacts/{WS}", json={"alias": "plain-x", "manifest": {"name": "p"}}, headers=H)
    for method, path, kw in [
        ("get", "branches", {}),
        ("get", "files", {}),
        ("post", "diff", {"json": {"base": "a", "head": "b"}}),
        ("post", "prs", {"json": {"title": "t", "source_branch": "x"}}),
    ]:
        r = await getattr(client, method)(f"/artifacts/{WS}/plain-x/git/{path}", headers=H, **kw)
        assert r.status_code == 400 and "git storage" in r.text, (path, r.status_code, r.text)
