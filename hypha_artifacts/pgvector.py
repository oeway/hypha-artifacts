"""PostgreSQL-based vector search engine using pgvector extension with partition-by-dimension approach.

Ported from hypha/hypha/pgvector.py — standalone version without hypha dependencies.
"""

import json
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Union

import numpy as np
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger("hypha_artifacts.pgvector")


class Vector:
    """pgvector type helper for converting vectors to/from PostgreSQL format."""

    @staticmethod
    def to_pg(value) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, np.ndarray):
            return f"[{','.join(str(float(x)) for x in value.flatten())}]"
        elif isinstance(value, (list, tuple)):
            return f"[{','.join(str(float(x)) for x in value)}]"
        elif isinstance(value, bytes):
            arr = np.frombuffer(value, dtype=np.float32)
            return f"[{','.join(str(float(x)) for x in arr)}]"
        return value

    @staticmethod
    def from_pg(value):
        if value is None:
            return None
        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, str):
            value = value.strip("[]")
            if value:
                return [float(x.strip()) for x in value.split(",")]
            return []
        return value


class PgVectorSearchEngine:
    """PostgreSQL-based vector search engine using pgvector with partition-by-dimension."""

    def __init__(self, engine, prefix: str = "vec"):
        if engine.dialect.name == "sqlite":
            raise ValueError("PgVectorSearchEngine requires PostgreSQL with pgvector extension.")
        self._engine = engine
        self._prefix = prefix
        self._sessionmaker = async_sessionmaker(
            self._engine, expire_on_commit=False, class_=AsyncSession
        )
        self._initialized = False
        self._created_parent_tables = set()

    def _calculate_ivfflat_parameters(self, row_count: int) -> tuple:
        if row_count <= 100:
            lists = max(1, min(row_count // 10, 10))
        elif row_count < 1_000_000:
            lists = max(10, row_count // 1000)
        else:
            lists = int(math.sqrt(row_count))
        probes = max(1, int(math.sqrt(lists)))
        return lists, probes

    async def _ensure_initialized(self):
        if self._initialized:
            return
        async with self._engine.begin() as conn:
            try:
                await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            except ProgrammingError:
                logger.warning("Could not create pgvector extension")
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {self._prefix}"))
            await conn.execute(text(f"""
                CREATE TABLE IF NOT EXISTS {self._prefix}.collection_registry (
                    collection_id BIGINT PRIMARY KEY,
                    collection_name TEXT UNIQUE NOT NULL,
                    dim INT NOT NULL CHECK (dim > 0 AND dim <= 2048),
                    vector_fields JSONB NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT now()
                )
            """))
        self._initialized = True

    def _get_collection_id(self, collection_name: str) -> int:
        return abs(hash(collection_name)) % (2**31)

    def _get_parent_table(self, dim: int) -> str:
        return f"{self._prefix}.emb_{dim}_parent"

    def _get_child_table(self, dim: int, collection_id: int) -> str:
        return f"{self._prefix}.emb_{dim}_parent_c{collection_id}"

    async def _ensure_parent_table_exists(self, dim: int):
        if dim in self._created_parent_tables:
            return
        parent_table = self._get_parent_table(dim)
        async with self._engine.begin() as conn:
            result = await conn.execute(text(f"""
                SELECT EXISTS (
                    SELECT FROM information_schema.tables
                    WHERE table_schema = '{self._prefix}'
                    AND table_name = 'emb_{dim}_parent'
                )
            """))
            if not result.scalar():
                await conn.execute(text(f"""
                    CREATE TABLE {parent_table} (
                        collection_id BIGINT NOT NULL,
                        id TEXT NOT NULL,
                        vector vector({dim}) NOT NULL,
                        manifest JSONB,
                        created_at TIMESTAMPTZ DEFAULT now(),
                        PRIMARY KEY (collection_id, id)
                    ) PARTITION BY LIST (collection_id)
                """))
        self._created_parent_tables.add(dim)

    async def create_collection(
        self,
        collection_name: str,
        dimension: int = 384,
        distance_metric: str = "cosine",
        overwrite: bool = False,
        **kwargs,
    ):
        await self._ensure_initialized()
        if dimension <= 0 or dimension > 2048:
            raise ValueError(f"Dimension {dimension} must be between 1 and 2048")
        if distance_metric.lower() not in ("cosine", "l2", "ip"):
            raise ValueError(f"Distance metric must be 'cosine', 'l2', or 'ip', got {distance_metric}")

        await self._ensure_parent_table_exists(dimension)
        collection_id = self._get_collection_id(collection_name)

        async with self._engine.begin() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_id FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            if result.fetchone():
                if overwrite:
                    await self.delete_collection(collection_name)
                else:
                    raise ValueError(f"Collection {collection_name} already exists.")

            metadata = {"dimension": dimension, "distance_metric": distance_metric.lower()}
            embedding_model = kwargs.get("embedding_model")
            if embedding_model:
                metadata["embedding_model"] = embedding_model

            await conn.execute(text(f"""
                INSERT INTO {self._prefix}.collection_registry
                (collection_id, collection_name, dim, vector_fields)
                VALUES (:cid, :name, :dim, :meta)
                ON CONFLICT (collection_id) DO UPDATE SET
                    collection_name = EXCLUDED.collection_name,
                    dim = EXCLUDED.dim,
                    vector_fields = EXCLUDED.vector_fields
            """), {"cid": collection_id, "name": collection_name, "dim": dimension, "meta": json.dumps(metadata)})

            parent_table = self._get_parent_table(dimension)
            child_table = self._get_child_table(dimension, collection_id)
            child_simple = child_table.split(".")[-1]

            await conn.execute(text(f"""
                CREATE TABLE IF NOT EXISTS {child_table}
                PARTITION OF {parent_table}
                FOR VALUES IN ({collection_id})
            """))

            ops_map = {"cosine": "vector_cosine_ops", "l2": "vector_l2_ops", "ip": "vector_ip_ops"}
            ops = ops_map.get(distance_metric.lower(), "vector_cosine_ops")

            try:
                await conn.execute(text(f"""
                    CREATE INDEX IF NOT EXISTS {child_simple}_hnsw
                    ON {child_table} USING ivfflat (vector {ops}) WITH (lists = 1)
                """))
            except ProgrammingError:
                try:
                    await conn.execute(text(f"""
                        CREATE INDEX IF NOT EXISTS {child_simple}_hnsw
                        ON {child_table} USING hnsw (vector {ops})
                    """))
                except ProgrammingError:
                    logger.warning(f"Could not create vector index for {collection_name}")

            await conn.execute(text(f"CREATE INDEX IF NOT EXISTS {child_simple}_cid ON {child_table} (collection_id)"))
            await conn.execute(text(f"CREATE INDEX IF NOT EXISTS {child_simple}_created ON {child_table} (created_at DESC)"))

    async def delete_collection(self, collection_name: str, **kwargs):
        await self._ensure_initialized()
        async with self._engine.begin() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_id, dim FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            row = result.fetchone()
            if not row:
                return
            collection_id, dim = row
            parent_table = self._get_parent_table(dim)
            child_table = self._get_child_table(dim, collection_id)
            try:
                await conn.execute(text(f"ALTER TABLE {parent_table} DETACH PARTITION {child_table}"))
                await conn.execute(text(f"DROP TABLE IF EXISTS {child_table}"))
            except ProgrammingError as e:
                logger.warning(f"Could not drop partition {child_table}: {e}")
            await conn.execute(text(f"""
                DELETE FROM {self._prefix}.collection_registry WHERE collection_name = :name
            """), {"name": collection_name})

    async def list_collections(self) -> List[Dict[str, str]]:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_name FROM {self._prefix}.collection_registry ORDER BY collection_name
            """))
            return [{"name": row[0]} for row in result.fetchall()]

    async def count(self, collection_name: str) -> int:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_id, dim FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            row = result.fetchone()
            if not row:
                return 0
            collection_id, dim = row
            parent_table = self._get_parent_table(dim)
            count_result = await conn.execute(text(f"""
                SELECT COUNT(*) FROM {parent_table} WHERE collection_id = :cid
            """), {"cid": collection_id})
            return count_result.scalar() or 0

    async def _get_metadata(self, collection_name: str) -> Dict[str, Any]:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT vector_fields, dim FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            row = result.fetchone()
            if not row:
                raise ValueError(f"Collection {collection_name} not found")
            metadata_json, dim = row
            metadata = json.loads(metadata_json) if isinstance(metadata_json, str) else metadata_json
            metadata.setdefault("dimension", dim)
            metadata.setdefault("distance_metric", "cosine")
            return metadata

    async def add_vectors(
        self,
        collection_name: str,
        vectors: List[Dict[str, Any]],
        update: bool = False,
        **kwargs,
    ) -> List[str]:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_id, dim, vector_fields FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            row = result.fetchone()
            if not row:
                raise ValueError(f"Collection {collection_name} not found")
            collection_id, dim, metadata_json = row
            metadata = json.loads(metadata_json) if isinstance(metadata_json, str) else metadata_json
            embedding_model = metadata.get("embedding_model")

        parent_table = self._get_parent_table(dim)
        ids = []

        async with self._sessionmaker() as session:
            for vec_data in vectors:
                if "id" in vec_data:
                    vector_id = str(vec_data["id"])
                else:
                    if update:
                        raise ValueError("ID is required for update operation.")
                    vector_id = str(uuid.uuid4())
                ids.append(vector_id)

                vector_value = vec_data.get("vector")
                if vector_value is None:
                    raise ValueError("'vector' field is required")

                if isinstance(vector_value, np.ndarray):
                    vec_list = vector_value.astype("float32").tolist()
                elif isinstance(vector_value, (list, tuple)):
                    vec_list = list(vector_value)
                elif isinstance(vector_value, bytes):
                    vec_list = np.frombuffer(vector_value, dtype=np.float32).tolist()
                elif isinstance(vector_value, str):
                    if embedding_model:
                        embeddings = await self._embed_texts([vector_value], embedding_model)
                        vec_list = embeddings[0] if isinstance(embeddings[0], list) else embeddings[0].tolist()
                    else:
                        raise ValueError("Text vector provided but no embedding model configured")
                else:
                    raise ValueError(f"Invalid vector type: {type(vector_value)}")

                vector_str = f"[{','.join(map(str, vec_list))}]"
                manifest = vec_data.get("manifest", {})
                manifest_str = json.dumps(manifest) if manifest else None

                if update:
                    await session.execute(text(f"""
                        UPDATE {parent_table}
                        SET vector = CAST(:vector AS vector), manifest = :manifest
                        WHERE collection_id = :cid AND id = :id
                    """), {"cid": collection_id, "id": vector_id, "vector": vector_str, "manifest": manifest_str})
                else:
                    try:
                        await session.execute(text(f"""
                            INSERT INTO {parent_table} (collection_id, id, vector, manifest)
                            VALUES (:cid, :id, CAST(:vector AS vector), :manifest)
                        """), {"cid": collection_id, "id": vector_id, "vector": vector_str, "manifest": manifest_str})
                    except IntegrityError:
                        logger.warning(f"Vector {vector_id} already exists, skipping")
            await session.commit()
        return ids

    async def remove_vectors(self, collection_name: str, ids: List[str], **kwargs):
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_id, dim FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            row = result.fetchone()
            if not row:
                raise ValueError(f"Collection {collection_name} not found")
            collection_id, dim = row

        parent_table = self._get_parent_table(dim)
        async with self._sessionmaker() as session:
            for vid in ids:
                await session.execute(text(f"""
                    DELETE FROM {parent_table} WHERE collection_id = :cid AND id = :id
                """), {"cid": collection_id, "id": str(vid)})
            await session.commit()

    async def get_vector(self, collection_name: str, id: str) -> Dict[str, Any]:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_id, dim FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            row = result.fetchone()
            if not row:
                raise ValueError(f"Collection {collection_name} not found")
            collection_id, dim = row

        parent_table = self._get_parent_table(dim)
        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT id, vector, manifest FROM {parent_table}
                WHERE collection_id = :cid AND id = :id
            """), {"cid": collection_id, "id": str(id)})
            row = result.fetchone()
            if not row:
                raise ValueError(f"Vector {id} not found in collection {collection_name}")
            vector_id, vector_col, manifest = row
            data = {"id": vector_id}
            if vector_col is not None:
                data["vector"] = Vector.from_pg(vector_col)
            if manifest:
                data.update(manifest if isinstance(manifest, dict) else json.loads(manifest))
            return data

    async def list_vectors(
        self,
        collection_name: str,
        offset: int = 0,
        limit: int = 10,
        include_vectors: bool = False,
        order_by: Optional[str] = None,
        pagination: Optional[bool] = False,
    ) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_id, dim FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            row = result.fetchone()
            if not row:
                raise ValueError(f"Collection {collection_name} not found")
            collection_id, dim = row

        parent_table = self._get_parent_table(dim)
        select_clause = "id, vector, manifest" if include_vectors else "id, manifest"
        order_clause = f" ORDER BY {order_by}" if order_by else " ORDER BY id"

        async with self._engine.connect() as conn:
            total = None
            if pagination:
                cr = await conn.execute(text(f"""
                    SELECT COUNT(*) FROM {parent_table} WHERE collection_id = :cid
                """), {"cid": collection_id})
                total = cr.scalar()

            result = await conn.execute(text(f"""
                SELECT {select_clause} FROM {parent_table}
                WHERE collection_id = :cid {order_clause}
                LIMIT :limit OFFSET :offset
            """), {"cid": collection_id, "limit": limit, "offset": offset})
            rows = result.fetchall()

            vectors = []
            for row in rows:
                if include_vectors:
                    vid, vcol, manifest = row
                    vd = {"id": vid, "vector": Vector.from_pg(vcol)}
                else:
                    vid, manifest = row
                    vd = {"id": vid}
                if manifest:
                    vd.update(manifest if isinstance(manifest, dict) else json.loads(manifest))
                vectors.append(vd)

        if pagination:
            return {"items": vectors, "total": total, "offset": offset, "limit": limit}
        return vectors

    async def search_vectors(
        self,
        collection_name: str,
        query_vector: Optional[Union[List[float], "np.ndarray", str]] = None,
        filters: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = 5,
        offset: Optional[int] = 0,
        include_vectors: bool = False,
        order_by: Optional[str] = None,
        pagination: Optional[bool] = False,
    ) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
        await self._ensure_initialized()

        async with self._engine.connect() as conn:
            result = await conn.execute(text(f"""
                SELECT collection_id, dim, vector_fields FROM {self._prefix}.collection_registry
                WHERE collection_name = :name
            """), {"name": collection_name})
            row = result.fetchone()
            if not row:
                raise ValueError(f"Collection {collection_name} not found")
            collection_id, dim, metadata_json = row
            metadata = json.loads(metadata_json) if isinstance(metadata_json, str) else metadata_json
            distance_metric = metadata.get("distance_metric", "cosine").upper()
            embedding_model = metadata.get("embedding_model")

        parent_table = self._get_parent_table(dim)

        # Process query vector
        vector_query = None
        if query_vector is not None:
            if isinstance(query_vector, np.ndarray):
                vector_query = Vector.to_pg(query_vector)
            elif isinstance(query_vector, (list, tuple)):
                vector_query = f"[{','.join(map(str, query_vector))}]"
            elif isinstance(query_vector, str):
                if embedding_model:
                    embeddings = await self._embed_texts([query_vector], embedding_model)
                    vec_list = embeddings[0] if isinstance(embeddings[0], list) else embeddings[0].tolist()
                    vector_query = f"[{','.join(map(str, vec_list))}]"
                else:
                    raise ValueError("Text query provided but no embedding model configured")
            else:
                raise ValueError(f"Invalid query_vector type: {type(query_vector)}")

        # Build WHERE
        where_clauses = [f"collection_id = {collection_id}"]
        params: Dict[str, Any] = {"collection_id": collection_id}

        if filters:
            fidx = 0
            for field, value in filters.items():
                if isinstance(value, dict):
                    for op, operand in value.items():
                        fidx += 1
                        pname = f"f_{field}_{fidx}"
                        if op == "$like":
                            where_clauses.append(f"manifest->>'{field}' ILIKE :{pname}")
                            params[pname] = str(operand)
                        elif op == "$in":
                            in_params = []
                            for i, item in enumerate(operand):
                                ip = f"{pname}_{i}"
                                in_params.append(f":{ip}")
                                params[ip] = str(item)
                            where_clauses.append(f"manifest->>'{field}' IN ({','.join(in_params)})")
                        elif op == "$all":
                            jv = json.dumps(operand).replace("'", "''")
                            where_clauses.append(f"manifest->'{field}' @> '{jv}'::jsonb")
                        elif op == "$gt":
                            where_clauses.append(f"(manifest->>'{field}')::float > :{pname}")
                            params[pname] = float(operand)
                        elif op == "$gte":
                            where_clauses.append(f"(manifest->>'{field}')::float >= :{pname}")
                            params[pname] = float(operand)
                        elif op == "$lt":
                            where_clauses.append(f"(manifest->>'{field}')::float < :{pname}")
                            params[pname] = float(operand)
                        elif op == "$lte":
                            where_clauses.append(f"(manifest->>'{field}')::float <= :{pname}")
                            params[pname] = float(operand)
                        elif op == "$ne":
                            where_clauses.append(f"manifest->>'{field}' != :{pname}")
                            params[pname] = str(operand)
                        elif op == "$regex":
                            where_clauses.append(f"manifest->>'{field}' ~ :{pname}")
                            params[pname] = str(operand)
                        else:
                            where_clauses.append(f"manifest->'{field}'->>'{op}' = :{pname}")
                            params[pname] = str(operand)
                elif isinstance(value, (list, tuple)) and len(value) == 2:
                    where_clauses.append(
                        f"(manifest->>'{field}')::float BETWEEN :min_{field} AND :max_{field}"
                    )
                    params[f"min_{field}"] = value[0]
                    params[f"max_{field}"] = value[1]
                else:
                    if isinstance(value, str) and "%" in value:
                        where_clauses.append(f"manifest->>'{field}' ILIKE :filter_{field}")
                    else:
                        where_clauses.append(f"manifest->>'{field}' = :filter_{field}")
                    params[f"filter_{field}"] = str(value)

        where_clause = " AND ".join(where_clauses)

        # SELECT fields
        select_fields = ["id", "manifest"]
        if include_vectors:
            select_fields.insert(1, "vector")
        if vector_query:
            if distance_metric == "COSINE":
                select_fields.append("(vector <=> CAST(:query_vector AS vector)) AS distance")
                select_fields.append("(1 - (vector <=> CAST(:query_vector AS vector))) AS _score")
            elif distance_metric == "L2":
                select_fields.append("(vector <-> CAST(:query_vector AS vector)) AS distance")
                select_fields.append("(1 / (1 + (vector <-> CAST(:query_vector AS vector)))) AS _score")
            elif distance_metric == "IP":
                select_fields.append("(vector <#> CAST(:query_vector AS vector)) AS distance")
                select_fields.append("(vector <#> CAST(:query_vector AS vector)) AS _score")
            else:
                select_fields.append("(vector <=> CAST(:query_vector AS vector)) AS distance")
                select_fields.append("(1 - (vector <=> CAST(:query_vector AS vector))) AS _score")

        select_clause = ", ".join(select_fields)

        # ORDER BY
        if vector_query and not order_by:
            ops = {"COSINE": "<=>", "L2": "<->", "IP": "<#>"}
            op = ops.get(distance_metric, "<=>")
            direction = "DESC" if distance_metric == "IP" else "ASC"
            order_clause = f" ORDER BY (vector {op} CAST(:query_vector AS vector)) {direction}"
        elif order_by:
            order_clause = f" ORDER BY {order_by}"
        else:
            order_clause = " ORDER BY id"

        async with self._sessionmaker() as session:
            if vector_query:
                try:
                    cr = await session.execute(text(f"""
                        SELECT COUNT(*) FROM {parent_table} WHERE collection_id = :cid
                    """), {"cid": collection_id})
                    row_count = cr.scalar() or 0
                    _, probes = self._calculate_ivfflat_parameters(row_count)
                    await session.execute(text(f"SET ivfflat.probes = {probes}"))
                except Exception:
                    pass

            total = None
            if pagination:
                cr = await session.execute(text(f"SELECT COUNT(*) FROM {parent_table} WHERE {where_clause}"), params)
                total = cr.scalar()

            if vector_query:
                params["query_vector"] = vector_query
            params["limit"] = limit
            params["offset"] = offset

            result = await session.execute(text(f"""
                SELECT {select_clause} FROM {parent_table}
                WHERE {where_clause} {order_clause}
                LIMIT :limit OFFSET :offset
            """), params)
            rows = result.fetchall()

            vectors = []
            for row in rows:
                rd = dict(row._mapping)
                vd = {"id": rd["id"]}
                if "vector" in rd:
                    vd["vector"] = Vector.from_pg(rd["vector"])
                manifest = rd.get("manifest")
                if manifest:
                    vd.update(manifest if isinstance(manifest, dict) else json.loads(manifest))
                if "_score" in rd:
                    vd["_score"] = rd["_score"]
                vectors.append(vd)

        if pagination:
            return {"items": vectors, "total": total, "offset": offset, "limit": limit}
        return vectors

    async def _embed_texts(self, texts: List[str], embedding_model: str) -> List:
        import asyncio
        if embedding_model.startswith("fastembed:"):
            model_name = embedding_model.split(":")[1]
        elif "/" in embedding_model:
            model_name = embedding_model
        else:
            raise ValueError(f"Unsupported embedding model: {embedding_model}")
        from fastembed import TextEmbedding
        model = TextEmbedding(model_name=model_name)
        loop = asyncio.get_event_loop()
        return list(await loop.run_in_executor(None, model.embed, texts))
