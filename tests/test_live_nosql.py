"""Live-server verification for the NoSQL adapters (§4).

Skipped unless DBUNIVERSE_LIVE_NOSQL=1 (default suite stays offline/fast).
Spins NOTHING up itself — point it at real servers, e.g.:

  docker run -d --name dbu-mongo  -p 27017:27017 mongo:7
  docker run -d --name dbu-redis  -p 6379:6379  redis:7-alpine
  docker run -d --name dbu-es     -p 9200:9200  \
      -e discovery.type=single-node -e xpack.security.enabled=false \
      -e ES_JAVA_OPTS='-Xms512m -Xmx512m' \
      docker.elastic.co/elasticsearch/elasticsearch:9.0.0
  # NOTE: the elasticsearch-py major must match the server major
  # (client 9 / server 9, client 8 / server 8, ...).
  docker run -d --name dbu-cassandra -p 9042:9042 cassandra:4.1

  DBUNIVERSE_LIVE_NOSQL=1 pytest tests/test_live_nosql.py -q

Each test seeds its own db/keyspace/index, drives the adapter through its
REAL driver path (no injected clients), asserts inspect/fetch/execute,
then cleans up.
"""
import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("DBUNIVERSE_LIVE_NOSQL") != "1",
    reason="live NoSQL verification is opt-in (DBUNIVERSE_LIVE_NOSQL=1)",
)

HOST = os.environ.get("DBUNIVERSE_NOSQL_HOST", "127.0.0.1")


def _port(name, default):
    return int(os.environ.get(name, default))


# --------------------------------------------------------------------- Mongo
def test_live_mongodb_adapter():
    pymongo = pytest.importorskip("pymongo")
    from adapters.nosql_adapter import MongoDBAdapter
    from adapters.base import ConnectionConfig
    from core.language_engine import extract_runnable, generate
    from core.models import Relationship
    from core.query_builder import JoinSpec, QuerySpec, SelectedColumn

    client = pymongo.MongoClient(HOST, _port("MONGO_PORT", 27017),
                                 serverSelectionTimeoutMS=10000)
    db = client["dbu_live"]
    client.drop_database("dbu_live")
    db.users.insert_many([
        {"_id": 1, "name": "ada", "age": 36},
        {"_id": 2, "name": "alan", "age": 41},
    ])
    db.orders.insert_many([
        {"_id": 10, "user_id": 1, "total": 9.5},
        {"_id": 11, "user_id": 2, "total": 4.0},
    ])
    try:
        cfg = ConnectionConfig(adapter_id="mongodb", kind="remote", host=HOST,
                               port=_port("MONGO_PORT", 27017), database="dbu_live",
                               extra={"collection": "users"})
        ad = MongoDBAdapter(cfg)  # real pymongo path, no injection
        schema = ad.inspect_schema()
        table_names = {t.name for t in schema.tables}
        assert "dbu_live.users" in table_names and "dbu_live.orders" in table_names, table_names
        users = schema.table("dbu_live.users")
        cols = {c.name: c for c in users.columns}
        assert cols["_id"].primary_key and cols["name"].data_type == "VARCHAR"
        assert cols["age"].data_type == "INTEGER"
        # fetch_page with a real $gte column filter
        _c, rows, total = ad.fetch_page("dbu_live.users", page=1, page_size=10,
                                        column_filter=("age", ">=", 40))
        assert total == 1 and "alan" in rows[0]
        # generated $lookup pipeline -> extract -> execute on the live server
        rel = Relationship("dbu_live.users", "_id", "dbu_live.orders", "user_id",
                           kind="confirmed")
        spec = QuerySpec(dialect="mongodb", from_table="dbu_live.users",
                         selects=[SelectedColumn("dbu_live.users", "name"),
                                  SelectedColumn("dbu_live.orders", "total",
                                                 alias="order_totals")],
                         joins=[JoinSpec(rel, from_table="dbu_live.users",
                                         to_table="dbu_live.orders")])
        text = generate("mongodb", schema, spec)
        assert "$lookup" in text
        # $lookup must name the BARE collection, with a field-safe alias
        assert '"from": "orders"' in text and '"as": "dbu_live_orders"' in text, text
        assert '"$dbu_live_orders.total"' in text
        sql_text, stages = extract_runnable("mongodb", text)
        assert "collection: dbu_live.users" in sql_text
        _cols, rows = ad.execute_query(sql_text, stages)
        assert len(rows) == 2, rows
        assert _cols == ["name", "order_totals"], _cols
        assert "9.5" in str(rows[0]) and "4.0" in str(rows[1]), rows
        ad.close()
    finally:
        client.drop_database("dbu_live")
        client.close()


# --------------------------------------------------------------------- Redis
def test_live_redis_adapter():
    redis_lib = pytest.importorskip("redis")
    from adapters.nosql_adapter import RedisAdapter
    from adapters.base import AdapterError, ConnectionConfig

    client = redis_lib.Redis(host=HOST, port=_port("REDIS_PORT", 6379), db=15,
                             decode_responses=True, socket_connect_timeout=10)
    client.flushdb()
    client.set("user:1", "ada")
    client.set("user:2", "alan")
    client.hset("profile:1", mapping={"city": "London"})
    client.sadd("tags", "a", "b")
    try:
        cfg = ConnectionConfig(adapter_id="redis", kind="remote", host=HOST,
                               port=_port("REDIS_PORT", 6379), database="15")
        ad = RedisAdapter(cfg)  # real redis-py path
        schema = ad.inspect_schema()
        assert schema.tables[0].name == "keys"
        _c, rows, total = ad.fetch_page("keys", page=1, page_size=10, search="user")
        assert total == 2
        _c, rows = ad.execute_query("GET user:1")
        assert rows == [("ada",)]
        _c, rows = ad.execute_query("HGETALL profile:1")
        assert dict(rows) == {"city": "London"}
        with pytest.raises(AdapterError):
            ad.execute_query("SET user:3 mallory")  # writes refused even live
        ad.close()
    finally:
        client.flushdb()
        client.close()


# --------------------------------------------------------------- Elasticsearch
def test_live_elasticsearch_adapter():
    es_lib = pytest.importorskip("elasticsearch")
    from adapters.elasticsearch_adapter import ElasticsearchAdapter
    from adapters.base import ConnectionConfig

    client = es_lib.Elasticsearch(f"http://{HOST}:{_port('ES_PORT', 9200)}")
    client.indices.delete(index="dbu-orders", ignore_unavailable=True)
    client.indices.create(index="dbu-orders", mappings={"properties": {
        "customer": {"type": "keyword"},
        "total": {"type": "double"},
    }})
    client.index(index="dbu-orders", id=1, document={"customer": "ada", "total": 9.5})
    client.index(index="dbu-orders", id=2, document={"customer": "alan", "total": 4.0})
    client.indices.refresh(index="dbu-orders")
    try:
        cfg = ConnectionConfig(adapter_id="elasticsearch", kind="remote", host=HOST,
                               port=_port("ES_PORT", 9200),
                               extra={"index": "dbu-orders"})
        ad = ElasticsearchAdapter(cfg)  # real elasticsearch-py path
        schema = ad.inspect_schema()
        assert "dbu-orders" in {t.name for t in schema.tables}
        cols = {c.name: c.data_type for c in schema.table("dbu-orders").columns}
        assert cols["customer"] == "VARCHAR" and cols["total"] == "DOUBLE"
        _c, rows, total = ad.fetch_page("dbu-orders", page=1, page_size=10,
                                        column_filter=("total", ">=", 5))
        assert total == 1 and len(rows) == 1
        _c, rows = ad.execute_query("{}", {"query": {"term": {"customer": {"value": "ada"}}}})
        assert len(rows) == 1
        ad.close()
    finally:
        client.indices.delete(index="dbu-orders", ignore_unavailable=True)
        client.close()


# ----------------------------------------------------------------- Cassandra
def test_live_cassandra_adapter():
    cassandra_lib = pytest.importorskip("cassandra")
    from adapters.cassandra_adapter import CassandraAdapter
    from adapters.base import ConnectionConfig

    from cassandra.cluster import Cluster as _CassCluster
    cluster = _CassCluster([HOST], port=_port("CASSANDRA_PORT", 9042))
    session = cluster.connect()
    session.execute("DROP KEYSPACE IF EXISTS dbu_live")
    session.execute(
        "CREATE KEYSPACE dbu_live WITH replication = "
        "{'class': 'SimpleStrategy', 'replication_factor': 1}")
    session.execute(
        "CREATE TABLE dbu_live.orders (id int PRIMARY KEY, customer text, total double)")
    session.execute("INSERT INTO dbu_live.orders (id, customer, total) VALUES (1, 'ada', 9.5)")
    session.execute("INSERT INTO dbu_live.orders (id, customer, total) VALUES (2, 'alan', 4.0)")
    try:
        cfg = ConnectionConfig(adapter_id="cassandra", kind="remote", host=HOST,
                               port=_port("CASSANDRA_PORT", 9042), database="dbu_live")
        ad = CassandraAdapter(cfg)  # real cassandra-driver path
        schema = ad.inspect_schema()
        assert schema.table("dbu_live.orders") is not None, [t.name for t in schema.tables]
        cols = {c.name: c for c in schema.table("dbu_live.orders").columns}
        assert cols["id"].primary_key and cols["id"].data_type == "INT"
        _c, rows, total = ad.fetch_page("dbu_live.orders", page=1, page_size=10)
        assert total == 2 and len(rows) == 2
        _c, rows = ad.execute_query("SELECT id, customer FROM dbu_live.orders LIMIT 5;")
        assert len(rows) == 2
        ad.close()
    finally:
        session.execute("DROP KEYSPACE IF EXISTS dbu_live")
        cluster.shutdown()
