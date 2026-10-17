import psycopg

from common import ROOT

schema = (ROOT / "rag/sql/schema.sql").read_text(encoding="utf-8")

with psycopg.connect("", connect_timeout=10, options="-c statement_timeout=30000") as connection:
    connection.execute(schema)

print("Database schema initialized")
