"""Scale / robustness behaviour: ranges, big listings, zip64, batch deletes, large copies,
concurrent uploads, failure atomicity."""

import asyncio
import io
import zipfile

import pytest

from hypha_artifacts import s3 as s3mod
from tests.conftest import make_token

WS = "scale-ws"


def H(t):
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture
def tok():
    return make_token("scaler", WS)


async def _art(client, tok, alias, files):
    r = await client.post(f"/artifacts/{WS}", json={"alias": alias, "manifest": {"name": alias}, "stage": True},
                          headers=H(tok))
    assert r.status_code == 200, r.text
    for p, data in files:
        r = await client.put(f"/files/{WS}/{alias}/{p}?stage=true", content=data, headers=H(tok))
        assert r.status_code == 200, r.text
    assert (await client.post(f"/artifacts/{WS}/{alias}/commit", json={}, headers=H(tok))).status_code == 200


async def _bulk_put(s3_controller, art_id, n, prefix="many/"):
    """Write n objects straight into the artifact's v0 folder (fast setup for big listings)."""
    sem = asyncio.Semaphore(12)

    async def one(i):
        async with sem:
            await s3_controller.put_file(WS, art_id, 0, f"{prefix}f{i:05d}.txt", b"x")
    await asyncio.gather(*[one(i) for i in range(n)])


# ── downloads: Content-Length, ETag, Range ────────────────────────────────


async def test_download_headers_and_ranges(client, tok):
    body = bytes(range(256)) * 400  # 102400 bytes
    await _art(client, tok, "rng", [("blob.bin", body)])
    r = await client.get(f"/files/{WS}/rng/blob.bin", headers=H(tok))
    assert r.status_code == 200 and r.content == body
    assert int(r.headers["content-length"]) == len(body)
    assert r.headers["accept-ranges"] == "bytes" and r.headers.get("etag") and r.headers.get("last-modified")
    for rng, expect in (("bytes=0-99", body[:100]), ("bytes=100-", body[100:]), ("bytes=-10", body[-10:]),
                        ("bytes=102300-999999", body[102300:])):
        r = await client.get(f"/files/{WS}/rng/blob.bin", headers={**H(tok), "Range": rng})
        assert r.status_code == 206, rng
        assert r.content == expect, rng
        assert int(r.headers["content-length"]) == len(expect)
        assert r.headers["content-range"].endswith(f"/{len(body)}")
    for bad in ("bytes=999999-", "bytes=50-10", "items=0-1"):
        r = await client.get(f"/files/{WS}/rng/blob.bin", headers={**H(tok), "Range": bad})
        assert r.status_code == 416, bad


# ── listings: one level, early stop, no silent truncation ─────────────────


async def test_delimiter_listing_and_paging(client, tok, s3_controller):
    await _art(client, tok, "big", [("top.txt", b"t"), ("sub/a.txt", b"a"), ("sub/deeper/b.txt", b"b")])
    art = (await client.get(f"/artifacts/{WS}/big", headers=H(tok))).json()
    await _bulk_put(s3_controller, art["_id"], 2500)
    r = await client.get(f"/files/{WS}/big", params={"delimiter": "/"}, headers=H(tok))
    items = r.json()
    assert [(i["type"], i["name"]) for i in items] == [("directory", "many"), ("directory", "sub"), ("file", "top.txt")]
    r = await client.get(f"/files/{WS}/big", params={"delimiter": "/", "prefix": "sub/"}, headers=H(tok))
    assert [(i["type"], i["path"]) for i in r.json()] == [("directory", "sub/deeper"), ("file", "sub/a.txt")]
    # page through 2500 files in one folder
    seen = []
    for offset in range(0, 2600, 1000):
        r = await client.get(f"/files/{WS}/big", params={"delimiter": "/", "prefix": "many/", "offset": offset,
                                                       "limit": 1000}, headers=H(tok))
        seen += [i["name"] for i in r.json()]
    assert len(seen) == 2500 and len(set(seen)) == 2500 and seen == sorted(seen)
    # recursive listing still complete (limit raised up to 10000)
    r = await client.get(f"/files/{WS}/big", params={"limit": 10000}, headers=H(tok))
    assert len(r.json()) == 2503
    assert (await client.get(f"/files/{WS}/big", params={"delimiter": ","}, headers=H(tok))).status_code == 400


# ── zip: ZIP64, exact length, many members ────────────────────────────────


async def test_zip64_many_members_exact(client, tok, s3_controller):
    await _art(client, tok, "zipmany", [("a.txt", b"hello")])
    art = (await client.get(f"/artifacts/{WS}/zipmany", headers=H(tok))).json()
    await _bulk_put(s3_controller, art["_id"], 600, prefix="d/")
    r = await client.get(f"/artifacts/{WS}/zipmany/zip", headers=H(tok))
    assert r.status_code == 200
    assert int(r.headers["content-length"]) == len(r.content)
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert zf.testzip() is None and len(zf.namelist()) == 601
    assert zf.read("a.txt") == b"hello"


async def test_zip_missing_requested_file_is_404(client, tok):
    await _art(client, tok, "zipmiss", [("a.txt", b"a")])
    r = await client.get(f"/artifacts/{WS}/zipmiss/zip", params=[("file", "a.txt"), ("file", "nope.txt")],
                         headers=H(tok))
    assert r.status_code == 404


def test_zip_size_model_matches_stream_zip_for_unicode_and_many():
    from datetime import datetime
    from stat import S_IFREG
    from stream_zip import stream_zip, NO_COMPRESSION_64
    from hypha_artifacts.artifact import _calculate_zip_size
    files = [("a.txt", 3), ("ünï/cødé.txt", 0), ("x/" + "y" * 200, 17)] + [(f"d/{i}.bin", i) for i in range(50)]
    real = sum(len(c) for c in stream_zip(
        [(p, datetime.now(), S_IFREG | 0o600, NO_COMPRESSION_64, (b"x" * n,)) for p, n in files]))
    assert _calculate_zip_size(files) == real
    assert _calculate_zip_size([]) == sum(len(c) for c in stream_zip(()))


# ── deletes: batched, complete ────────────────────────────────────────────


async def test_delete_artifact_with_thousands_of_files(client, tok, s3_controller):
    await _art(client, tok, "bulkdel", [("a.txt", b"a")])
    art = (await client.get(f"/artifacts/{WS}/bulkdel", headers=H(tok))).json()
    await _bulk_put(s3_controller, art["_id"], 2500)
    assert (await client.delete(f"/artifacts/{WS}/bulkdel", headers=H(tok))).status_code == 200
    async with s3_controller._get_client() as c:
        left = (await c.list_objects_v2(Bucket=s3_controller.config.bucket,
                                        Prefix=f"{WS}/artifacts/{art['_id']}/")).get("KeyCount", 0)
    assert left == 0


# ── copies above the single-copy limit use multipart copy ─────────────────


async def test_large_copy_uses_multipart(client, tok, s3_controller, monkeypatch):
    big = bytes(range(256)) * (48 * 1024)  # 12 MiB
    await _art(client, tok, "bigsrc", [("big.bin", big)])
    monkeypatch.setattr(s3mod, "MAX_SINGLE_COPY", 1024 * 1024)      # pretend >1 MiB is "too big"
    monkeypatch.setattr(s3mod, "COPY_PART", 5 * 1024 * 1024)        # S3 minimum part size
    r = await client.post(f"/artifacts/{WS}/bigsrc/duplicate", json={"target_alias": "bigdst"}, headers=H(tok))
    assert r.status_code == 200, r.text
    await client.post(f"/artifacts/{WS}/bigdst/commit", json={}, headers=H(tok))
    r = await client.get(f"/files/{WS}/bigdst/big.bin", headers=H(tok))
    assert r.status_code == 200 and r.content == big


# ── concurrency: parallel uploads don't lose staging entries/counts ───────


async def test_concurrent_staged_uploads_are_all_recorded(client, tok):
    r = await client.post(f"/artifacts/{WS}", json={"alias": "par", "manifest": {"name": "p"}, "stage": True},
                          headers=H(tok))
    assert r.status_code == 200

    async def up(i):
        return await client.put(f"/files/{WS}/par/f{i:02d}.txt?stage=true", content=f"{i}".encode(), headers=H(tok))
    rs = await asyncio.gather(*[up(i) for i in range(25)])
    assert all(x.status_code == 200 for x in rs), [x.text for x in rs if x.status_code != 200]
    staged = (await client.get(f"/artifacts/{WS}/par", headers=H(tok))).json()["staging"]
    assert {f["path"] for f in staged if "path" in f} == {f"f{i:02d}.txt" for i in range(25)}
    assert (await client.post(f"/artifacts/{WS}/par/commit", json={}, headers=H(tok))).status_code == 200
    a = (await client.get(f"/artifacts/{WS}/par", headers=H(tok))).json()
    assert a["file_count"] == 25
    assert len((await client.get(f"/files/{WS}/par", headers=H(tok))).json()) == 25


async def test_overwrite_does_not_inflate_file_count(client, tok):
    await _art(client, tok, "cnt", [("a.txt", b"1")])
    for v in (b"2", b"3"):
        assert (await client.put(f"/files/{WS}/cnt/a.txt", content=v, headers=H(tok))).status_code == 200
    a = (await client.get(f"/artifacts/{WS}/cnt", headers=H(tok))).json()
    assert a["file_count"] == 1


# ── failure atomicity ─────────────────────────────────────────────────────


async def test_failed_inplace_backup_blocks_write(client, tok, s3_controller, monkeypatch):
    await _art(client, tok, "bk", [("a.txt", b"ORIGINAL")])
    await client.put(f"/artifacts/{WS}/bk", json={"manifest": {"n": 2}, "stage": True}, headers=H(tok))

    async def boom(*a, **k):
        raise RuntimeError("copy failed")
    monkeypatch.setattr(s3_controller, "_copy", boom)
    with pytest.raises(RuntimeError):  # (the test transport re-raises; prod returns a sanitized 500)
        await client.put(f"/files/{WS}/bk/a.txt?stage=true", content=b"EDITED", headers=H(tok))
    monkeypatch.undo()
    r = await client.get(f"/files/{WS}/bk/a.txt", headers=H(tok))
    assert r.content == b"ORIGINAL"


async def test_failed_upload_unrecords_staging(client, tok, s3_controller, monkeypatch):
    r = await client.post(f"/artifacts/{WS}", json={"alias": "fu", "manifest": {"name": "f"}, "stage": True},
                          headers=H(tok))

    async def boom(*a, **k):
        raise RuntimeError("s3 down")
    monkeypatch.setattr(s3_controller, "put_file", boom)
    with pytest.raises(RuntimeError):
        await client.put(f"/files/{WS}/fu/x.txt?stage=true", content=b"x", headers=H(tok))
    monkeypatch.undo()
    staged = (await client.get(f"/artifacts/{WS}/fu", headers=H(tok))).json()["staging"] or []
    assert not any(f.get("path") == "x.txt" for f in staged)


async def test_s3_client_is_reused(s3_controller):
    async with s3_controller._get_client() as a:
        pass
    async with s3_controller._get_client() as b:
        pass
    assert a is b


# ── multipart: batch URLs, resume, abort, validation ──────────────────────


async def test_multipart_batch_resume_complete(client, tok):
    import httpx
    await _art(client, tok, "mpb", [("seed.txt", b"s")])
    part = 5 * 1024 * 1024
    data = bytes(range(256)) * (3 * part // 256 + 4)  # 3 full parts + a small tail
    n_parts = -(-len(data) // part)
    r = await client.post(f"/artifacts/{WS}/mpb/multipart/start",
                          json={"file_path": "big/data.bin", "size": len(data), "part_count": 2}, headers=H(tok))
    assert r.status_code == 200, r.text
    st = r.json()
    assert st["part_size"] >= 8 * 1024 * 1024 and len(st["urls"]) == 2
    uid = st["upload_id"]
    r = await client.post(f"/artifacts/{WS}/mpb/multipart/urls",
                          json={"file_path": "big/data.bin", "upload_id": uid,
                                "part_numbers": list(range(1, n_parts + 1)), "expires_in": 10 ** 9}, headers=H(tok))
    urls = r.json()["urls"]
    assert set(urls) == {str(i) for i in range(1, n_parts + 1)}
    assert "X-Amz-Expires=86400" in urls["1"]  # capped at 24 h
    async with httpx.AsyncClient() as raw:
        # upload only the first two parts ("interrupted"), then resume from the listing
        for i in (1, 2):
            assert (await raw.put(urls[str(i)], content=data[(i - 1) * part:i * part])).status_code == 200
        r = await client.post(f"/artifacts/{WS}/mpb/multipart/parts",
                              json={"file_path": "big/data.bin", "upload_id": uid}, headers=H(tok))
        done = {p["part_number"] for p in r.json()["parts"]}
        assert done == {1, 2}
        for i in range(1, n_parts + 1):
            if i not in done:
                assert (await raw.put(urls[str(i)], content=data[(i - 1) * part:i * part])).status_code == 200
    parts = (await client.post(f"/artifacts/{WS}/mpb/multipart/parts",
                               json={"file_path": "big/data.bin", "upload_id": uid}, headers=H(tok))).json()["parts"]
    # complete with parts deliberately out of order (server sorts)
    r = await client.post(f"/artifacts/{WS}/mpb/multipart/complete",
                          json={"file_path": "big/data.bin", "upload_id": uid, "parts": list(reversed(parts))},
                          headers=H(tok))
    assert r.status_code == 200, r.text
    r = await client.get(f"/files/{WS}/mpb/big/data.bin", headers=H(tok))
    assert r.content == data
    assert (await client.get(f"/artifacts/{WS}/mpb", headers=H(tok))).json()["file_count"] == 2


async def test_multipart_abort_and_validation(client, tok):
    await _art(client, tok, "mpa", [("seed.txt", b"s")])
    uid = (await client.post(f"/artifacts/{WS}/mpa/multipart/start", json={"file_path": "x.bin"},
                             headers=H(tok))).json()["upload_id"]
    for bad in ([], [{"part_number": 1, "etag": "a"}, {"part_number": 1, "etag": "b"}],
                [{"part_number": 0, "etag": "a"}], [{"part_number": 10001, "etag": "a"}], [{"etag": "a"}]):
        r = await client.post(f"/artifacts/{WS}/mpa/multipart/complete",
                              json={"file_path": "x.bin", "upload_id": uid, "parts": bad}, headers=H(tok))
        assert r.status_code == 400, bad
    r = await client.post(f"/artifacts/{WS}/mpa/multipart/urls",
                          json={"file_path": "x.bin", "upload_id": uid, "part_numbers": [0]}, headers=H(tok))
    assert r.status_code == 400
    r = await client.post(f"/artifacts/{WS}/mpa/multipart/urls",
                          json={"file_path": "x.bin", "upload_id": uid, "part_numbers": list(range(1, 1002))},
                          headers=H(tok))
    assert r.status_code == 400
    assert (await client.post(f"/artifacts/{WS}/mpa/multipart/start", json={}, headers=H(tok))).status_code == 400
    r = await client.post(f"/artifacts/{WS}/mpa/multipart/abort", json={"file_path": "x.bin", "upload_id": uid},
                          headers=H(tok))
    assert r.status_code == 200
    r = await client.post(f"/artifacts/{WS}/mpa/multipart/parts", json={"file_path": "x.bin", "upload_id": uid},
                          headers=H(tok))
    assert r.status_code >= 400  # upload is gone
    stranger = make_token("stranger", "other-ws")
    r = await client.post(f"/artifacts/{WS}/mpa/multipart/start", json={"file_path": "y.bin"}, headers=H(stranger))
    assert r.status_code == 403


def test_part_size_recommendation():
    from hypha_artifacts.artifact import ArtifactController as C
    MiB, GiB = 1024 ** 2, 1024 ** 3
    assert C.recommend_part_size(None) == 16 * MiB
    assert C.recommend_part_size(100 * MiB) == 8 * MiB
    for size in (50 * GiB, 500 * GiB, 5 * 1024 * GiB):
        ps = C.recommend_part_size(size)
        assert ps % MiB == 0 and -(-size // ps) <= 9001 and ps <= 5 * GiB


# ── cursor pagination: constant cost per page, complete and ordered ───────


async def test_cursor_paging_files_and_dirs(client, tok, s3_controller):
    await _art(client, tok, "cur", [("top.txt", b"t"), ("a-dir/x.txt", b"x"), ("z-dir/y.txt", b"y")])
    art = (await client.get(f"/artifacts/{WS}/cur", headers=H(tok))).json()
    await _bulk_put(s3_controller, art["_id"], 2500, prefix="many/")
    # one level, small pages: dirs never repeat, nothing skipped
    seen, cursor, pages = [], "", 0
    while True:
        r = await client.get(f"/files/{WS}/cur", params={"delimiter": "/", "limit": 2, "cursor": cursor},
                             headers=H(tok))
        assert r.status_code == 200
        seen += [(e["type"], e["name"]) for e in r.json()]
        pages += 1
        cursor = r.headers.get("x-next-cursor")
        if not cursor:
            break
    assert seen == [("directory", "a-dir"), ("directory", "many"), ("file", "top.txt"), ("directory", "z-dir")]
    # deep folder: 2500 files in 1000-entry pages, in order, no duplicates
    names, cursor = [], ""
    while cursor is not None:
        r = await client.get(f"/files/{WS}/cur", params={"delimiter": "/", "prefix": "many/", "limit": 1000,
                                                       "cursor": cursor}, headers=H(tok))
        names += [e["name"] for e in r.json()]
        cursor = r.headers.get("x-next-cursor")
    assert len(names) == 2500 and names == sorted(names) and len(set(names)) == 2500


async def test_forged_cursor_cannot_escape_artifact(client, tok):
    import base64
    await _art(client, tok, "cur2", [("a.txt", b"a")])
    await _art(client, tok, "cur3", [("secret.txt", b"s")])
    for raw in ("../", "../../cur3", "\x00", "a" * 3000):
        c = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
        r = await client.get(f"/files/{WS}/cur2", params={"cursor": c}, headers=H(tok))
        assert r.status_code in (200, 400)
        assert all("secret" not in e["path"] for e in (r.json() if r.status_code == 200 else []))
    assert (await client.get(f"/files/{WS}/cur2", params={"cursor": "!!!"}, headers=H(tok))).status_code == 400
