"""Live checks use temporary tables; existing document/chunk rows are never changed."""
import pytest
from common import DIMENSIONS, TENANT, connect
from ingest import mark_versions
from psycopg.types.json import Jsonb

pytestmark = pytest.mark.live


@pytest.fixture
def temporary_documents():
    with connect() as connection:
        connection.execute("""CREATE TEMP TABLE documents (
            id TEXT PRIMARY KEY, tenant_id TEXT, repo_id TEXT,
            source_uri TEXT, metadata JSONB, is_current BOOLEAN
        )""")
        yield connection


@pytest.mark.parametrize("order", [("new", "old"), ("old", "new")])
def test_backfill_order_and_reruns_keep_the_newest_version(temporary_documents, order):
    connection = temporary_documents
    dates = {"old": "2026-10-06T11:11:00Z", "new": "2026-10-12T15:41:34Z"}
    for document_id in (*order, *order):
        source = {"document_key": "test:UPGRADE.md", "source_uri": document_id, "committed_at": dates[document_id]}
        with connection.transaction():
            current = mark_versions(connection, "rag-temporary-test", source, document_id)
            connection.execute(
                """INSERT INTO documents VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT(id) DO UPDATE SET is_current=EXCLUDED.is_current""",
                (document_id, TENANT, "rag-temporary-test", document_id, Jsonb(source), current),
            )
    rows = connection.execute("SELECT id,is_current FROM documents ORDER BY id").fetchall()
    assert rows == [{"id": "new", "is_current": True}, {"id": "old", "is_current": False}]


def test_live_vector_schema_matches_python():
    with connect() as connection:
        row = connection.execute("""SELECT format_type(a.atttypid,a.atttypmod) AS type
            FROM pg_attribute a JOIN pg_class c ON a.attrelid=c.oid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname='chunks' AND a.attname='embedding'""").fetchone()
        assert row["type"] == f"vector({DIMENSIONS})"
        assert connection.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_historical_scope_and_similarity_gate(mode):
    from bridgewatch_rag import config, retrieval

    # Mechanical SQL regression test. Separate benchmark results use measured embeddings.
    query_vector = retrieval.checked_vector([1, *([0] * (DIMENSIONS - 1))])
    with connect() as db:
        for table in ("documents", "chunks"):
            db.execute(f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING ALL)")
        for sha, version, current, vector in (("old", "1", False, query_vector), ("new", "2", True, -query_vector)):
            meta = {"provider": "example", "sdk_version": version, "commit_sha": sha, "api_version": version,
                    "packages": [{"name": "example-sdk", "ecosystem": "pypi"}]}
            db.execute("INSERT INTO documents VALUES (%s,%s,'scope',%s,'external',%s,'raw',%s)",
                       (sha, TENANT, sha, Jsonb(meta), current))
            db.execute("INSERT INTO chunks (document_id,position,content,input_hash,embedding_model,embedding)"
                       " VALUES (%s,0,'upgrade with these four exact words','hash',%s,%s)", (sha, config.EMBEDDING_MODEL, vector))
        def find(query="upgrade", **kw):
            return [r.commit_sha for r in retrieval.search(query, connection=db, embed=lambda _: query_vector,
                    collections=["scope"], mode=mode, package_name="example-sdk", ecosystem="pypi", **kw)]
        assert find() == ["new"]
        assert find(min_similarity=0.5) == []
        assert find(sdk_version="1", min_similarity=0.99) == ["old"]
        assert find(commit_sha="old", api_version="1") == ["old"]
        assert find(commit_sha="old", api_version="2") == []
        assert find("these four exact words", min_similarity=0.5) == []
        assert find("four exact", min_similarity=0.5, allow_scoped_phrase=True) == []
        assert find("these four exact words", min_similarity=0.5, allow_scoped_phrase=True) == (
            ["new"] if mode == "hybrid" else [])
