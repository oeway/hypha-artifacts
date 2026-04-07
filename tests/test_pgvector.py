"""Test PgVector Search Engine — direct API tests and HTTP endpoint tests."""

import pytest
import numpy as np

from tests.conftest import make_token

pytestmark = pytest.mark.asyncio


# ─── Helper ──────────────────────────────────────────────────────────────────

def auth(token: str):
    return {"Authorization": f"Bearer {token}"}


# ─── Direct PgVectorSearchEngine tests ──────────────────────────────────────

async def test_create_and_list_collection(vector_engine):
    """Create a collection and list it."""
    await vector_engine.create_collection("test_col", dimension=128, distance_metric="cosine", overwrite=True)
    collections = await vector_engine.list_collections()
    assert any(c["name"] == "test_col" for c in collections)
    count = await vector_engine.count("test_col")
    assert count == 0


async def test_add_and_search_vectors(vector_engine):
    """Add vectors and search by similarity."""
    await vector_engine.create_collection("search_col", dimension=64, distance_metric="cosine", overwrite=True)

    vectors = [
        {"id": "v1", "vector": np.random.rand(64).tolist(), "manifest": {"desc": "First", "score": 0.8}},
        {"id": "v2", "vector": np.random.rand(64).tolist(), "manifest": {"desc": "Second", "score": 0.6}},
        {"id": "v3", "vector": np.random.rand(64).tolist(), "manifest": {"desc": "Third", "score": 0.9}},
    ]
    ids = await vector_engine.add_vectors("search_col", vectors)
    assert len(ids) == 3
    assert await vector_engine.count("search_col") == 3

    # Similarity search
    results = await vector_engine.search_vectors("search_col", query_vector=np.random.rand(64).tolist(), limit=2)
    assert len(results) == 2
    assert "_score" in results[0]

    # Filter search — numeric range
    results = await vector_engine.search_vectors("search_col", filters={"score": [0.7, 1.0]}, limit=10)
    assert all(r["score"] >= 0.7 for r in results)

    # Filter search — exact match
    results = await vector_engine.search_vectors("search_col", filters={"desc": "First"}, limit=10)
    assert len(results) >= 1

    # Get specific vector
    vec = await vector_engine.get_vector("search_col", "v1")
    assert vec["id"] == "v1"
    assert "desc" in vec


async def test_update_vectors(vector_engine):
    """Update existing vectors."""
    await vector_engine.create_collection("update_col", dimension=32, distance_metric="l2", overwrite=True)
    await vector_engine.add_vectors("update_col", [
        {"id": "u1", "vector": np.ones(32).tolist(), "manifest": {"label": "original"}},
    ])
    await vector_engine.add_vectors("update_col", [
        {"id": "u1", "vector": np.zeros(32).tolist(), "manifest": {"label": "updated"}},
    ], update=True)
    vec = await vector_engine.get_vector("update_col", "u1")
    assert vec["label"] == "updated"
    assert np.allclose(vec["vector"], np.zeros(32))


async def test_list_vectors_pagination(vector_engine):
    """Paginate through vectors."""
    await vector_engine.create_collection("page_col", dimension=64, distance_metric="cosine", overwrite=True)
    vectors = [
        {"id": f"p{i}", "vector": np.random.rand(64).tolist(), "manifest": {"idx": i}}
        for i in range(25)
    ]
    await vector_engine.add_vectors("page_col", vectors)

    page1 = await vector_engine.list_vectors("page_col", offset=0, limit=10, pagination=True)
    assert page1["total"] == 25
    assert len(page1["items"]) == 10

    page2 = await vector_engine.list_vectors("page_col", offset=10, limit=10, pagination=True)
    assert len(page2["items"]) == 10


async def test_remove_vectors(vector_engine):
    """Remove vectors from a collection."""
    await vector_engine.create_collection("rm_col", dimension=64, distance_metric="cosine", overwrite=True)
    vectors = [
        {"id": f"r{i}", "vector": np.random.rand(64).tolist(), "manifest": {"c": f"C{i}"}}
        for i in range(5)
    ]
    await vector_engine.add_vectors("rm_col", vectors)
    await vector_engine.remove_vectors("rm_col", ["r1", "r3"])
    assert await vector_engine.count("rm_col") == 3
    remaining = await vector_engine.list_vectors("rm_col")
    ids = [v["id"] for v in remaining]
    assert "r1" not in ids and "r3" not in ids
    assert "r0" in ids and "r2" in ids and "r4" in ids


async def test_delete_collection(vector_engine):
    """Delete a collection."""
    await vector_engine.create_collection("del_col", dimension=64, distance_metric="cosine", overwrite=True)
    await vector_engine.add_vectors("del_col", [
        {"id": "x1", "vector": np.random.rand(64).tolist()},
    ])
    await vector_engine.delete_collection("del_col")
    collections = await vector_engine.list_collections()
    assert not any(c["name"] == "del_col" for c in collections)
    with pytest.raises(ValueError):
        await vector_engine.get_vector("del_col", "x1")


async def test_complex_filters(vector_engine):
    """Complex filter operators."""
    await vector_engine.create_collection("filter_col", dimension=32, distance_metric="l2", overwrite=True)
    vectors = [
        {"id": "p1", "vector": np.random.rand(32).tolist(), "manifest": {"cat": "electronics", "price": 999.99}},
        {"id": "p2", "vector": np.random.rand(32).tolist(), "manifest": {"cat": "electronics", "price": 1499.99}},
        {"id": "p3", "vector": np.random.rand(32).tolist(), "manifest": {"cat": "clothing", "price": 299.99}},
        {"id": "p4", "vector": np.random.rand(32).tolist(), "manifest": {"cat": "electronics", "price": 599.99}},
    ]
    await vector_engine.add_vectors("filter_col", vectors)

    # Category filter
    results = await vector_engine.search_vectors("filter_col", filters={"cat": "electronics"}, limit=10)
    assert len(results) == 3
    assert all(r["cat"] == "electronics" for r in results)

    # Price range
    results = await vector_engine.search_vectors("filter_col", filters={"price": [500, 1000]}, limit=10)
    assert all(500 <= r["price"] <= 1000 for r in results)


async def test_advanced_filter_operators(vector_engine):
    """$in, $like, $gt, $gte, $lt, $lte, $ne, $regex, $all operators."""
    await vector_engine.create_collection("adv_col", dimension=32, distance_metric="cosine", overwrite=True)
    vectors = [
        {"id": "v1", "vector": np.random.rand(32).tolist(), "manifest": {
            "category": "electronics", "price": 100.0, "name": "Laptop Computer",
            "tags": ["computer", "electronics", "portable"], "rating": 4.5,
        }},
        {"id": "v2", "vector": np.random.rand(32).tolist(), "manifest": {
            "category": "electronics", "price": 50.0, "name": "Wireless Mouse",
            "tags": ["mouse", "electronics", "wireless"], "rating": 4.0,
        }},
        {"id": "v3", "vector": np.random.rand(32).tolist(), "manifest": {
            "category": "furniture", "price": 200.0, "name": "Office Chair",
            "tags": ["chair", "furniture", "office"], "rating": 4.8,
        }},
        {"id": "v4", "vector": np.random.rand(32).tolist(), "manifest": {
            "category": "books", "price": 25.0, "name": "Python Programming",
            "tags": ["book", "programming", "python"], "rating": 4.2,
        }},
        {"id": "v5", "vector": np.random.rand(32).tolist(), "manifest": {
            "category": "electronics", "price": 150.0, "name": "Tablet Device",
            "tags": ["tablet", "electronics", "touchscreen"], "rating": 3.9,
        }},
    ]
    await vector_engine.add_vectors("adv_col", vectors)

    # $in
    results = await vector_engine.search_vectors("adv_col", filters={"category": {"$in": ["electronics", "books"]}}, limit=10)
    assert len(results) == 4
    assert {r["category"] for r in results} == {"electronics", "books"}

    # $like
    results = await vector_engine.search_vectors("adv_col", filters={"name": {"$like": "%Computer%"}}, limit=10)
    assert len(results) == 1 and results[0]["id"] == "v1"

    # $gt + $lt
    results = await vector_engine.search_vectors("adv_col", filters={"price": {"$gt": 50, "$lt": 150}}, limit=10)
    assert len(results) == 1 and results[0]["price"] == 100.0

    # $gte + $lte
    results = await vector_engine.search_vectors("adv_col", filters={"rating": {"$gte": 4.0, "$lte": 4.5}}, limit=10)
    assert len(results) == 3

    # $ne
    results = await vector_engine.search_vectors("adv_col", filters={"category": {"$ne": "electronics"}}, limit=10)
    assert len(results) == 2 and "electronics" not in {r["category"] for r in results}

    # $regex
    results = await vector_engine.search_vectors("adv_col", filters={"name": {"$regex": "^(Wireless|Office)"}}, limit=10)
    assert len(results) == 2

    # $all (array containment)
    results = await vector_engine.search_vectors("adv_col", filters={"tags": {"$all": ["electronics", "portable"]}}, limit=10)
    assert len(results) == 1 and results[0]["id"] == "v1"

    # Combined operators
    results = await vector_engine.search_vectors("adv_col", filters={
        "category": {"$in": ["electronics", "furniture"]}, "price": {"$gte": 100}, "rating": {"$gt": 4.0},
    }, limit=10)
    assert len(results) == 2


async def test_invalid_dimension(vector_engine):
    """Invalid dimensions rejected."""
    with pytest.raises(ValueError, match="Dimension 3000 must be between 1 and 2048"):
        await vector_engine.create_collection("bad", dimension=3000, overwrite=True)
    with pytest.raises(ValueError, match="Dimension 0 must be between 1 and 2048"):
        await vector_engine.create_collection("bad", dimension=0, overwrite=True)


async def test_inner_product_distance(vector_engine):
    """Inner product distance metric."""
    await vector_engine.create_collection("ip_col", dimension=32, distance_metric="ip", overwrite=True)
    v1 = np.random.rand(32); v1 /= np.linalg.norm(v1)
    v2 = np.random.rand(32); v2 /= np.linalg.norm(v2)
    await vector_engine.add_vectors("ip_col", [
        {"id": "ip1", "vector": v1.tolist()},
        {"id": "ip2", "vector": v2.tolist()},
    ])
    q = np.random.rand(32); q /= np.linalg.norm(q)
    results = await vector_engine.search_vectors("ip_col", query_vector=q.tolist(), limit=2)
    assert len(results) == 2 and "_score" in results[0]


async def test_multiple_dimensions(vector_engine):
    """Different collections with different dimensions."""
    await vector_engine.create_collection("dim128", dimension=128, overwrite=True)
    await vector_engine.create_collection("dim64", dimension=64, overwrite=True)
    await vector_engine.add_vectors("dim128", [{"id": "a", "vector": np.random.rand(128).tolist()}])
    await vector_engine.add_vectors("dim64", [{"id": "b", "vector": np.random.rand(64).tolist()}])
    assert await vector_engine.count("dim128") == 1
    assert await vector_engine.count("dim64") == 1
    meta128 = await vector_engine._get_metadata("dim128")
    meta64 = await vector_engine._get_metadata("dim64")
    assert meta128["dimension"] == 128
    assert meta64["dimension"] == 64


# ─── HTTP endpoint tests ────────────────────────────────────────────────────

async def test_vector_http_create_collection(client, admin_token):
    """Create a vector collection via HTTP."""
    resp = await client.post(
        "/api/vectors/collections",
        json={"collection_name": "http_col", "dimension": 32, "distance_metric": "cosine", "overwrite": True},
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    assert resp.json()["collection_name"] == "http_col"


async def test_vector_http_list_collections(client, admin_token):
    """List collections via HTTP."""
    await client.post(
        "/api/vectors/collections",
        json={"collection_name": "list_http_col", "dimension": 32, "overwrite": True},
        headers=auth(admin_token),
    )
    resp = await client.get("/api/vectors/collections", headers=auth(admin_token))
    assert resp.status_code == 200
    names = [c["name"] for c in resp.json()]
    assert "list_http_col" in names


async def test_vector_http_add_and_search(client, admin_token):
    """Add vectors and search via HTTP."""
    # Create collection
    await client.post(
        "/api/vectors/collections",
        json={"collection_name": "search_http", "dimension": 16, "overwrite": True},
        headers=auth(admin_token),
    )
    # Add vectors
    vectors = [
        {"id": "h1", "vector": np.random.rand(16).tolist(), "manifest": {"cat": "a", "val": 10}},
        {"id": "h2", "vector": np.random.rand(16).tolist(), "manifest": {"cat": "b", "val": 20}},
        {"id": "h3", "vector": np.random.rand(16).tolist(), "manifest": {"cat": "a", "val": 30}},
    ]
    resp = await client.post(
        "/api/vectors/collections/search_http/vectors",
        json={"vectors": vectors},
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    assert len(resp.json()["ids"]) == 3

    # Count
    resp = await client.get("/api/vectors/collections/search_http/count", headers=auth(admin_token))
    assert resp.json()["count"] == 3

    # Similarity search
    resp = await client.post(
        "/api/vectors/collections/search_http/search",
        json={"query_vector": np.random.rand(16).tolist(), "limit": 2},
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    results = resp.json()
    assert len(results) == 2
    assert "_score" in results[0]

    # Filter search
    resp = await client.post(
        "/api/vectors/collections/search_http/search",
        json={"filters": {"cat": "a"}, "limit": 10},
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 2


async def test_vector_http_get_and_list(client, admin_token):
    """Get single vector and list vectors via HTTP."""
    await client.post(
        "/api/vectors/collections",
        json={"collection_name": "getlist_http", "dimension": 8, "overwrite": True},
        headers=auth(admin_token),
    )
    await client.post(
        "/api/vectors/collections/getlist_http/vectors",
        json={"vectors": [
            {"id": "g1", "vector": np.random.rand(8).tolist(), "manifest": {"info": "first"}},
            {"id": "g2", "vector": np.random.rand(8).tolist(), "manifest": {"info": "second"}},
        ]},
        headers=auth(admin_token),
    )

    # Get single vector
    resp = await client.get("/api/vectors/collections/getlist_http/vectors/g1", headers=auth(admin_token))
    assert resp.status_code == 200
    assert resp.json()["id"] == "g1"

    # List vectors
    resp = await client.get(
        "/api/vectors/collections/getlist_http/vectors?limit=10",
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 2


async def test_vector_http_remove_and_delete(client, admin_token):
    """Remove vectors and delete collection via HTTP."""
    await client.post(
        "/api/vectors/collections",
        json={"collection_name": "rmdel_http", "dimension": 8, "overwrite": True},
        headers=auth(admin_token),
    )
    await client.post(
        "/api/vectors/collections/rmdel_http/vectors",
        json={"vectors": [
            {"id": "d1", "vector": np.random.rand(8).tolist()},
            {"id": "d2", "vector": np.random.rand(8).tolist()},
        ]},
        headers=auth(admin_token),
    )

    # Remove one vector
    resp = await client.request(
        "DELETE",
        "/api/vectors/collections/rmdel_http/vectors",
        json={"ids": ["d1"]},
        headers=auth(admin_token),
    )
    assert resp.status_code == 200

    # Count should be 1
    resp = await client.get("/api/vectors/collections/rmdel_http/count", headers=auth(admin_token))
    assert resp.json()["count"] == 1

    # Delete collection
    resp = await client.delete("/api/vectors/collections/rmdel_http", headers=auth(admin_token))
    assert resp.status_code == 200
