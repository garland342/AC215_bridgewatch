"""Live checks use temporary tables; existing document/chunk rows are never changed."""
import pytest
from psycopg.types.json import Jsonb

from common import DIMENSIONS, TENANT, connect
from ingest import mark_versions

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
