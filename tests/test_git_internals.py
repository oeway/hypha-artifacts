"""Module-level unit tests for hypha_artifacts.git.{refs,repo,object_store} against real MinIO.

No HTTP layer: S3GitRepo / S3RefsContainer / S3GitObjectStore are constructed directly
with a unique prefix per test, mirroring ArtifactController._s3_client_factory/_get_s3_config.
"""

import asyncio
import io
import uuid

import aiobotocore.session
import pytest
from dulwich.object_format import DEFAULT_OBJECT_FORMAT as SHA1
from dulwich.objects import Blob, Commit, Tag, Tree
from dulwich.pack import write_pack_objects

from hypha_artifacts.git.object_store import S3GitObjectStore, S3Pack
from hypha_artifacts.git.refs import S3InfoRefsContainer, S3RefsContainer
from hypha_artifacts.git.repo import S3GitRepo

ZERO = b"0" * 40


# ---------------------------------------------------------------------------
# helpers / fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def s3cfg(s3_controller):
    c = s3_controller.config
    return {
        "endpoint_url": c.endpoint_url,
        "access_key_id": c.access_key_id,
        "secret_access_key": c.secret_access_key,
        "region_name": c.region_name,
        "bucket": c.bucket,
        "prefix": c.prefix,
    }


@pytest.fixture
def factory(s3cfg):
    def _f():
        return aiobotocore.session.get_session().create_client(
            "s3",
            endpoint_url=s3cfg["endpoint_url"],
            aws_access_key_id=s3cfg["access_key_id"],
            aws_secret_access_key=s3cfg["secret_access_key"],
            region_name=s3cfg["region_name"],
        )
    return _f


@pytest.fixture
def prefix(s3cfg):
    return f"{s3cfg['prefix']}/{uuid.uuid4().hex}/.git"


def _make_commit(tree, parents=(), msg=b"msg", t=1700000000):
    c = Commit()
    c.tree = tree.id
    c.parents = list(parents)
    c.author = c.committer = b"Tester <t@example.com>"
    c.author_time = c.commit_time = t
    c.author_timezone = c.commit_timezone = 0
    c.message = msg
    return c


def _objects(content=b"hello\n", sub=b"nested\n", msg=b"init", parents=()):
    blob = Blob.from_string(content)
    sblob = Blob.from_string(sub)
    subtree = Tree()
    subtree.add(b"inner.txt", 0o100644, sblob.id)
    tree = Tree()
    tree.add(b"a.txt", 0o100644, blob.id)
    tree.add(b"dir", 0o40000, subtree.id)
    commit = _make_commit(tree, parents, msg)
    return blob, sblob, subtree, tree, commit


def _pack_bytes(objs):
    f = io.BytesIO()
    write_pack_objects(f, list(objs), SHA1)
    return f.getvalue()


async def _put_raw(factory, bucket, key, body):
    async with factory() as s3:
        await s3.put_object(Bucket=bucket, Key=key, Body=body)


async def _new_repo(factory, s3cfg, prefix, branch=b"main"):
    return await S3GitRepo.init_bare(factory, s3cfg["bucket"], prefix,
                                     default_branch=branch, s3_config=s3cfg)


# ---------------------------------------------------------------------------
# refs
# ---------------------------------------------------------------------------


async def test_ref_set_get_and_persist(factory, s3cfg, prefix):
    refs = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    sha = b"a" * 40
    assert await refs.get_ref_async(b"refs/heads/main") is None
    assert await refs.set_ref_async(b"refs/heads/main", sha) is True
    assert await refs.get_ref_async(b"refs/heads/main") == sha
    assert b"refs/heads/main" in refs
    assert refs[b"refs/heads/main"] == sha

    # a fresh container sees it from S3 (value stored with trailing newline, stripped)
    fresh = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    assert await fresh.get_all_refs_async() == {b"refs/heads/main": sha}
    assert list(fresh.keys(b"refs/heads/")) == [b"refs/heads/main"]
    assert list(fresh.keys(b"refs/tags/")) == []
    assert set(fresh.allkeys()) == {b"refs/heads/main"}


async def test_ref_cas_matching_and_stale(factory, s3cfg, prefix):
    refs = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    a, b, c = b"a" * 40, b"b" * 40, b"c" * 40
    await refs.set_ref_async(b"refs/heads/x", a)
    assert await refs.set_ref_async(b"refs/heads/x", b, old_value=c) is False
    assert await refs.get_ref_async(b"refs/heads/x") == a
    assert await refs.set_ref_async(b"refs/heads/x", b, old_value=a) is True
    assert await refs.get_ref_async(b"refs/heads/x") == b
    # stale delete rejected, matching delete accepted and persisted
    assert await refs.delete_ref_async(b"refs/heads/x", old_value=a) is False
    assert await refs.delete_ref_async(b"refs/heads/x", old_value=b) is True
    fresh = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    assert await fresh.get_ref_async(b"refs/heads/x") is None


async def test_ref_sync_cas_methods(factory, s3cfg, prefix):
    refs = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    a, b = b"a" * 40, b"b" * 40
    assert refs.add_if_new(b"refs/heads/n", a) is True
    assert refs.add_if_new(b"refs/heads/n", b) is False
    assert refs[b"refs/heads/n"] == a
    assert refs.set_if_equals(b"refs/heads/n", b, b) is False
    assert refs.set_if_equals(b"refs/heads/n", a, b) is True
    assert refs.set_if_equals(b"refs/heads/n", None, a) is True  # unconditional
    assert refs[b"refs/heads/n"] == a
    assert refs.remove_if_equals(b"refs/heads/n", b) is False
    assert b"refs/heads/n" in refs
    assert refs.remove_if_equals(b"refs/heads/n", a) is True
    assert b"refs/heads/n" not in refs
    # removing a non-existent ref: unconditional succeeds, conditional fails
    assert refs.remove_if_equals(b"refs/heads/ghost", None) is True
    assert refs.remove_if_equals(b"refs/heads/ghost", a) is False
    with pytest.raises(KeyError):
        refs[b"refs/heads/ghost"]


async def test_delete_nonexistent_ref(factory, s3cfg, prefix):
    refs = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    assert await refs.delete_ref_async(b"refs/heads/nope") is True
    assert await refs.delete_ref_async(b"refs/heads/nope", old_value=b"a" * 40) is False
    assert await refs.get_all_refs_async() == {}


async def test_ref_write_without_s3_config_raises(factory, s3cfg, prefix):
    refs = S3RefsContainer(factory, s3cfg["bucket"], prefix)
    with pytest.raises(RuntimeError, match="s3_config is required"):
        await refs.set_ref_async(b"refs/heads/main", b"a" * 40)
    assert b"refs/heads/main" not in refs


async def test_symbolic_refs_and_head_resolution(factory, s3cfg, prefix):
    refs = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await refs.set_symbolic_ref_async(b"HEAD", b"refs/heads/main")
    assert await refs.get_symref_async(b"HEAD") == b"refs/heads/main"
    with pytest.raises(KeyError):  # dangling symref
        refs[b"HEAD"]
    await refs.set_ref_async(b"refs/heads/main", b"d" * 40)
    assert refs[b"HEAD"] == b"d" * 40
    assert refs.get_symrefs() == {b"HEAD": b"refs/heads/main"}
    assert await refs.get_symref_async(b"refs/heads/main") is None
    # sync set_symbolic_ref (cache-only)
    refs.set_symbolic_ref(b"refs/heads/alias", b"refs/heads/main")
    assert refs[b"refs/heads/alias"] == b"d" * 40

    fresh = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await fresh.initialize()
    assert fresh[b"HEAD"] == b"d" * 40  # HEAD loaded separately from refs/ listing
    assert fresh.get_symrefs() == {b"HEAD": b"refs/heads/main"}


async def test_get_ref_reads_through_after_external_write(factory, s3cfg, prefix):
    refs = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await refs.initialize()
    await _put_raw(factory, s3cfg["bucket"], f"{prefix}/refs/heads/late", b"e" * 40 + b"\n")
    assert await refs.get_ref_async(b"refs/heads/late") == b"e" * 40


async def test_concurrent_cas_in_one_container_exactly_one_wins(factory, s3cfg, prefix):
    refs = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    base = b"0" * 39 + b"1"
    await refs.set_ref_async(b"refs/heads/race", base)
    cands = [bytes([c]) * 40 for c in b"abcdef"]
    results = await asyncio.gather(
        *(refs.set_ref_async(b"refs/heads/race", v, old_value=base) for v in cands)
    )
    final = await refs.get_ref_async(b"refs/heads/race")
    winners = [v for v, ok in zip(cands, results) if ok]
    assert final in cands
    assert winners == [final]


async def test_cas_across_containers_stale_cache_rejected(factory, s3cfg, prefix):
    base, a, b = b"1" * 40, b"a" * 40, b"b" * 40
    r1 = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await r1.set_ref_async(b"refs/heads/main", base)
    r2 = S3RefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await r2.initialize()
    assert await r1.set_ref_async(b"refs/heads/main", a, old_value=base) is True
    # r2's view is stale: the CAS must fail
    assert await r2.set_ref_async(b"refs/heads/main", b, old_value=base) is False


async def test_info_refs_and_peeled_tags(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    blob, sblob, subtree, tree, commit = _objects()
    tag = Tag()
    tag.name = b"v1"
    tag.object = (Commit, commit.id)
    tag.tagger = b"Tester <t@example.com>"
    tag.tag_time = 1700000000
    tag.tag_timezone = 0
    tag.message = b"release"
    await repo.object_store.add_objects_async(
        [(o, None) for o in (blob, sblob, subtree, tree, commit, tag)])
    await repo.ensure_packs_loaded()

    refs = repo.refs
    await refs.update_from_dict({b"refs/heads/main": commit.id,
                                 b"refs/tags/v1": tag.id,
                                 b"refs/tags/light": commit.id})
    assert refs.get_peeled(b"refs/tags/v1") == commit.id
    assert refs.get_peeled(b"refs/tags/light") == commit.id
    assert refs.get_peeled(b"refs/tags/missing") is None
    # an explicit peeled entry wins
    refs._refs_cache[b"refs/tags/x^{}"] = b"f" * 40
    assert refs.get_peeled(b"refs/tags/x") == b"f" * 40
    del refs._refs_cache[b"refs/tags/x^{}"]

    info = await repo.generate_info_refs_async()
    assert info.splitlines() == [
        commit.id + b"\trefs/heads/main",
        commit.id + b"\trefs/tags/light",
        tag.id + b"\trefs/tags/v1",
        commit.id + b"\trefs/tags/v1^{}",
    ]

    # peeling with unknown target sha returns the sha itself (KeyError swallowed)
    refs._refs_cache[b"refs/tags/dangling"] = b"9" * 40
    assert refs.get_peeled(b"refs/tags/dangling") == b"9" * 40


async def test_info_refs_without_object_store(factory, s3cfg, prefix):
    refs = S3InfoRefsContainer(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await refs.set_symbolic_ref_async(b"HEAD", b"refs/heads/main")
    await refs.set_ref_async(b"refs/tags/t", b"c" * 40)
    assert refs.get_peeled(b"refs/tags/t") == b"c" * 40
    assert await refs.generate_info_refs() == b"c" * 40 + b"\trefs/tags/t\n"


# ---------------------------------------------------------------------------
# repo
# ---------------------------------------------------------------------------


async def test_init_bare_requires_s3_config(factory, s3cfg, prefix):
    with pytest.raises(RuntimeError, match="s3_config is required"):
        await S3GitRepo.init_bare(factory, s3cfg["bucket"], prefix)


async def test_init_bare_and_initialize_idempotent(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix, branch=b"trunk")
    assert repo.bucket == s3cfg["bucket"] and repo.prefix == prefix
    assert repo.s3_client_factory is factory
    assert await repo.is_empty() is True
    assert await repo.head_async() is None
    with pytest.raises(KeyError):
        repo.head()

    async with factory() as s3:
        r = await s3.get_object(Bucket=s3cfg["bucket"], Key=f"{prefix}/HEAD")
        assert await r["Body"].read() == b"ref: refs/heads/trunk\n"
        await s3.head_object(Bucket=s3cfg["bucket"], Key=f"{prefix}/objects/pack/.gitkeep")

    r2 = S3GitRepo(factory, s3cfg["bucket"], prefix + "/", s3_config=s3cfg)
    assert r2.prefix == prefix
    await r2.initialize()
    await r2.initialize()  # no-op second time
    assert await r2.get_refs_async() == {b"HEAD": b"ref: refs/heads/trunk"}
    assert list(r2.object_store._pack_cache) == []  # .gitkeep is not a pack

    # init_bare again on same prefix keeps it a valid empty repo
    r3 = await _new_repo(factory, s3cfg, prefix, branch=b"trunk")
    assert await r3.is_empty() is True


async def test_repo_write_read_tree_and_files(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    blob, sblob, subtree, tree, commit = _objects()
    pack = _pack_bytes([blob, sblob, subtree, tree, commit])
    res = await repo.receive_pack_async(pack, {b"refs/heads/main": (ZERO, commit.id)})
    assert res == {b"refs/heads/main": None}
    assert await repo.is_empty() is False

    # read back from a completely fresh repo instance (from S3)
    fresh = S3GitRepo(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    assert await fresh.head_async() == commit.id
    assert await fresh.get_file_content_async("a.txt") == b"hello\n"
    assert await fresh.get_file_content_async("dir/inner.txt") == b"nested\n"
    assert await fresh.get_file_content_async("/dir/inner.txt") == b"nested\n"
    assert await fresh.get_file_content_async("dir") is None
    assert await fresh.get_file_content_async("nope.txt") is None
    assert await fresh.get_file_content_async("missing/inner.txt") is None
    assert await fresh.get_file_content_async("") is None
    assert await fresh.get_file_content_async("a.txt", commit_sha=commit.id) == b"hello\n"

    assert await fresh.get_tree_at_path_async("") == tree.id
    assert await fresh.get_tree_at_path_async("dir") == subtree.id
    assert await fresh.get_tree_at_path_async("dir/nope") is None

    def _nosha(entries):
        return [{k: v for k, v in e.items() if k != "sha"} for e in entries]
    listing = await fresh.list_tree_async()
    assert _nosha(listing) == [
        {"name": "a.txt", "type": "blob", "mode": "0o100644", "size": 6},
        {"name": "dir", "type": "tree", "mode": "0o40000", "size": None},
    ]
    assert _nosha(await fresh.list_tree_async("dir")) == [
        {"name": "inner.txt", "type": "blob", "mode": "0o100644", "size": 7}]
    assert await fresh.list_tree_async("nope") == []
    assert await fresh.list_tree_async("a.txt") == []  # a blob, not a tree

    info = await fresh.get_file_info_async("a.txt")
    assert {k: info[k] for k in ("name", "type", "mode", "size")} == {
        "name": "a.txt", "type": "blob", "mode": "0o100644", "size": 6}
    assert (await fresh.get_file_info_async("dir"))["type"] == "tree"
    assert (await fresh.get_file_info_async("dir/inner.txt"))["size"] == 7
    assert await fresh.get_file_info_async("dir/zzz") is None
    assert await fresh.get_file_info_async("x/y") is None
    assert await fresh.get_file_info_async(".") is None

    obj = await fresh.get_object_async(commit.id)
    assert isinstance(obj, Commit) and obj.message == b"init" and obj.tree == tree.id
    # binary 20-byte sha also accepted
    obj2 = await fresh.get_object_async(bytes.fromhex(blob.id.decode()))
    assert obj2.data == b"hello\n" and obj2.id == blob.id

    await fresh.ensure_packs_loaded()
    assert fresh.head() == commit.id
    assert fresh[commit.id].id == commit.id  # dulwich sync access after preload
    assert fresh._determine_file_mode() is False
    with pytest.raises(NotImplementedError):
        fresh.get_named_file("description")
    with pytest.raises(NotImplementedError):
        fresh._put_named_file("description", b"x")
    fresh.close()
    assert fresh.object_store._pack_cache == {}


async def test_list_tree_and_file_info_return_real_sha(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    blob, sblob, subtree, tree, commit = _objects()
    await repo.receive_pack_async(_pack_bytes([blob, sblob, subtree, tree, commit]),
                                  {b"refs/heads/main": (ZERO, commit.id)})
    listing = {e["name"]: e["sha"] for e in await repo.list_tree_async()}
    assert listing == {"a.txt": blob.id.decode(), "dir": subtree.id.decode()}
    assert (await repo.get_file_info_async("a.txt"))["sha"] == blob.id.decode()


async def test_repo_empty_listing_helpers(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    assert await repo.list_tree_async() == []
    assert await repo.get_tree_at_path_async("x") is None
    assert await repo.get_file_content_async("x") is None
    assert await repo.get_file_info_async("x") is None


async def test_receive_pack_updates_deletes_and_rejects(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    b1, s1, st1, t1, c1 = _objects()
    await repo.receive_pack_async(_pack_bytes([b1, s1, st1, t1, c1]),
                                  {b"refs/heads/main": (ZERO, c1.id)})
    b2, s2, st2, t2, c2 = _objects(content=b"v2\n", msg=b"second", parents=[c1.id])
    res = await repo.receive_pack_async(
        _pack_bytes([b2, t2, c2]),
        {
            b"refs/heads/main": (c1.id, c2.id),           # fast-forward ok
            b"refs/heads/stale": (b"f" * 40, c2.id),      # stale old -> rejected
            b"refs/heads/feat": (ZERO, c1.id),            # create
        })
    assert res == {b"refs/heads/main": None,
                   b"refs/heads/stale": "reference update rejected",
                   b"refs/heads/feat": None}
    assert len(repo.object_store._pack_cache) == 2
    assert await repo.get_file_content_async("a.txt") == b"v2\n"
    assert await repo.get_file_content_async("a.txt", commit_sha=c1.id) == b"hello\n"

    # delete: stale old rejected, matching ok, zero-old (unconditional) ok, no pack data
    res = await repo.receive_pack_async(b"", {
        b"refs/heads/feat": (c2.id, ZERO),
    })
    assert res == {b"refs/heads/feat": "reference update rejected"}
    res = await repo.receive_pack_async(b"", {b"refs/heads/feat": (c1.id, ZERO)})
    assert res == {b"refs/heads/feat": None}
    res = await repo.receive_pack_async(b"", {b"refs/heads/gone": (ZERO, ZERO)})
    assert res == {b"refs/heads/gone": None}
    refs = await repo.get_refs_async()
    assert b"refs/heads/feat" not in refs and refs[b"refs/heads/main"] == c2.id

    # repo-level set/delete with CAS
    assert await repo.set_ref_async(b"refs/heads/x", c1.id) is True
    assert await repo.set_ref_async(b"refs/heads/x", c2.id, old_value=c2.id) is False
    assert await repo.delete_ref_async(b"refs/heads/x", old_value=c2.id) is False
    assert await repo.delete_ref_async(b"refs/heads/x", old_value=c1.id) is True


async def test_receive_pack_corrupt_reports_error_per_ref(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    res = await repo.receive_pack_async(b"PACK-garbage-not-a-pack",
                                        {b"refs/heads/main": (ZERO, b"a" * 40)})
    assert res[b"refs/heads/main"].startswith("failed to process pack:")
    assert await repo.is_empty() is True
    assert repo.object_store._pack_cache == {}


async def test_receive_pack_ref_write_error_is_reported(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    repo.refs._s3_config = None  # writes now raise RuntimeError
    res = await repo.receive_pack_async(b"", {b"refs/heads/main": (ZERO, b"a" * 40)})
    assert "s3_config is required" in res[b"refs/heads/main"]


# ---------------------------------------------------------------------------
# object store
# ---------------------------------------------------------------------------


async def test_object_store_add_objects_and_read_back(factory, s3cfg, prefix):
    store = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await store.initialize()
    assert store.bucket == s3cfg["bucket"] and store.prefix == prefix
    assert store.s3_client_factory is factory
    assert await store.add_objects_async([]) is None

    blob, sblob, subtree, tree, commit = _objects()
    objs = [blob, sblob, subtree, tree, commit]
    name = await store.add_objects_async([(o, None) for o in objs])
    assert name.startswith("pack-") and len(name) == 45
    # re-adding identical content dedups to same pack
    assert await store.add_objects_async([(o, None) for o in objs]) == name
    assert list(store._pack_cache) == [name]

    for o in objs:
        assert await store.contains_async(o.id) is True
        t, raw = await store.get_raw_async(o.id)
        assert t == o.type_num and raw == o.as_raw_string()
    assert await store.contains_async(b"0" * 40) is False
    with pytest.raises(KeyError):
        await store.get_raw_async(b"0" * 40)

    # sync interface after preload
    assert store.contains_loose(blob.id) is False
    assert list(store._iter_loose_objects()) == []
    assert store._get_loose_object(blob.id) is None
    assert blob.id in store and store.contains_packed(blob.id)
    assert store.get_raw(blob.id) == (3, b"hello\n")
    with pytest.raises(KeyError):
        store.get_raw(b"1" * 40)
    assert list(store._iter_pack_names()) == [name]
    assert store._get_pack(name).name == name
    assert store._update_pack_cache() == [store._get_pack(name)]
    assert store._resolve_ext_ref(blob.id) == (3, b"hello\n")
    with pytest.raises(KeyError):
        store._resolve_ext_ref(b"1" * 40)

    # fresh store discovers the pack from S3
    fresh = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await fresh.initialize()
    assert list(fresh._pack_cache) == [name]
    assert blob.id not in fresh  # not loaded yet -> sync check is False
    assert (await fresh.get_raw_async(commit.id))[1] == commit.as_raw_string()


async def test_object_store_unsupported_sync_writes(factory, s3cfg, prefix):
    store = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    blob = Blob.from_string(b"x")
    with pytest.raises(NotImplementedError):
        store.add_object(blob)
    with pytest.raises(NotImplementedError):
        store.add_objects([(blob, None)])
    with pytest.raises(NotImplementedError):
        store._remove_pack_by_name("pack-x")
    with pytest.raises(NotImplementedError):
        store._upload_pack("pack-x", io.BytesIO(), io.BytesIO())

    f, commit, abort = store.add_pack()
    assert commit() is None  # empty -> nothing
    f, commit, abort = store.add_pack()
    f.write(b"PACKDATA")
    assert commit() == b"PACKDATA"


async def test_object_store_upload_requires_s3_config(factory, s3cfg, prefix):
    store = S3GitObjectStore(factory, s3cfg["bucket"], prefix)
    with pytest.raises(RuntimeError, match="s3_config is required"):
        await store.add_objects_async([(Blob.from_string(b"x"), None)])


async def test_object_store_empty_pack_not_stored(factory, s3cfg, prefix):
    store = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await store.initialize()
    assert await store.add_pack_async(_pack_bytes([])) == (None, None)
    assert store._pack_cache == {}


async def test_has_object_present_absent_binary(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    blob = Blob.from_string(b"present")
    await repo.object_store.add_objects_async([(blob, None)])
    assert await repo.has_object_async(blob.id) is True
    assert await repo.has_object_async(bytes.fromhex(blob.id.decode())) is True
    assert await repo.has_object_async(b"f" * 40) is False
    assert await repo.has_object_async(b"\x00" * 20) is False




@pytest.mark.parametrize("bad", [
    b"",
    b"xyz",
    b"a" * 39,
    b"z" * 40,
])
async def test_has_object_malformed_ids_do_not_crash(factory, s3cfg, prefix, bad):
    repo = await _new_repo(factory, s3cfg, prefix)
    await repo.object_store.add_objects_async([(Blob.from_string(b"present"), None)])
    try:
        result = await repo.has_object_async(bad)
    except AssertionError as e:  # dulwich bare assert, vanishes under python -O
        pytest.fail(f"has_object_async({bad!r}) raised bare AssertionError: {e!r}")
    except (ValueError, KeyError):
        return  # a clean, typed exception is acceptable
    assert result is False


async def test_has_object_on_empty_repo(factory, s3cfg, prefix):
    repo = await _new_repo(factory, s3cfg, prefix)
    assert await repo.has_object_async(b"a" * 40) is False
    with pytest.raises(KeyError):
        await repo.get_object_async(b"a" * 40)


async def test_thin_pack_is_fattened_against_existing_objects(factory, s3cfg, prefix):
    from dulwich.pack import write_pack_objects as wpo
    store = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await store.initialize()
    base = Blob.from_string(b"line\n" * 200)
    await store.add_objects_async([(base, None)])
    target = Blob.from_string(b"line\n" * 200 + b"extra\n")

    # Build a thin pack: target as a REF_DELTA against base, base NOT included.
    from dulwich.pack import create_delta, write_pack_header, write_pack_object, REF_DELTA
    import hashlib
    f = io.BytesIO()
    write_pack_header(f.write, 1)
    delta = b"".join(create_delta(base.as_raw_string(), target.as_raw_string()))
    sha = hashlib.sha1()
    write_pack_object(f.write, REF_DELTA, (base.sha().digest(), [delta]), SHA1, sha=sha)
    f.write(sha.digest())
    thin = f.getvalue()

    basename, checksum = await store.add_pack_async(thin)
    assert basename is not None and len(checksum) == 20
    fresh = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await fresh.initialize()
    t, raw = await fresh.get_raw_async(target.id)
    assert t == 3 and raw == target.as_raw_string()

    # without a resolver, a thin pack is rejected with dulwich's typed error (note: the
    # `elif ext_refs:` KeyError branch in _parse_pack_sync is unreachable for this reason)
    from dulwich.pack import UnresolvedDeltas
    with pytest.raises(UnresolvedDeltas):
        store._parse_pack_sync(thin, None)
    # a thin pack whose base is unknown to the store is rejected by receive_pack
    repo = S3GitRepo(factory, s3cfg["bucket"], prefix + "-other", s3_config=s3cfg)
    res = await repo.receive_pack_async(thin, {b"refs/heads/main": (ZERO, target.id)})
    assert res[b"refs/heads/main"].startswith("failed to process pack:")


async def test_missing_pack_files_raise_clean_error(factory, s3cfg, prefix):
    store = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    # a .pack whose .idx is missing
    await _put_raw(factory, s3cfg["bucket"], f"{prefix}/objects/pack/pack-{'a'*40}.pack", b"PACK")
    await store.initialize()
    assert list(store._pack_cache) == [f"pack-{'a'*40}"]
    from botocore.exceptions import ClientError
    with pytest.raises(ClientError):
        await store.contains_async(b"b" * 40)


async def test_corrupt_pack_in_s3_raises(factory, s3cfg, prefix):
    store = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    name = f"pack-{'c'*40}"
    await _put_raw(factory, s3cfg["bucket"], f"{prefix}/objects/pack/{name}.pack", b"garbage")
    await _put_raw(factory, s3cfg["bucket"], f"{prefix}/objects/pack/{name}.idx", b"garbage")
    await store.initialize()
    with pytest.raises(Exception) as ei:
        await store.get_raw_async(b"b" * 40)
    assert not isinstance(ei.value, (SystemExit, KeyboardInterrupt))


async def test_pack_cache_refresh_and_delete(factory, s3cfg, prefix):
    store = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await store.initialize()
    blob = Blob.from_string(b"deleteme")
    name = await store.add_objects_async([(blob, None)])
    other = S3GitObjectStore(factory, s3cfg["bucket"], prefix, s3_config=s3cfg)
    await other.initialize()
    assert await other.contains_async(blob.id) is True

    await store._delete_pack_async(name)
    new = await other._update_pack_cache_async()
    assert new == [] and other._pack_cache == {}
    assert await other.contains_async(blob.id) is False


async def test_s3pack_unloaded_guards(factory, s3cfg, prefix):
    p = S3Pack("pack-x", factory, s3cfg["bucket"], f"{prefix}/objects/pack")
    assert p.name == "pack-x"
    assert (b"a" * 40 in p) is False
    with pytest.raises(RuntimeError, match="not loaded"):
        p.get_raw(b"a" * 40)
    with pytest.raises(RuntimeError, match="not loaded"):
        p.get_stored_checksum()
    p.close()  # safe when never loaded
