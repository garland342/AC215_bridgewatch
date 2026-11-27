"""Provision database secrets and a SELECT-only Cloud Run database role.

Uses ADC and the administrator PG* environment. Password values are never
command-line arguments, deployment settings, or printed output. The managed
pipeline uses the existing ingestion account; serving uses a separate role.
"""

from __future__ import annotations

import argparse
import os
import secrets

import psycopg
from google.api_core.exceptions import NotFound
from google.cloud import secretmanager
from psycopg import sql


def ensure_secret(client, project: str, name: str, proposed: bytes, *, require_match: bool = False) -> bytes:
    resource = f"projects/{project}/secrets/{name}"
    try:
        existing = client.access_secret_version(request={"name": resource + "/versions/latest"}).payload.data
        if require_match and existing != proposed:
            raise ValueError(f"Existing secret {name} differs from the supplied database credential; rotate it explicitly")
        return existing
    except NotFound:
        try:
            client.get_secret(request={"name": resource})
        except NotFound:
            client.create_secret(request={"parent": f"projects/{project}", "secret_id": name,
                                          "secret": {"replication": {"automatic": {}}}})
        client.add_secret_version(request={"parent": resource, "payload": {"data": proposed}})
        return proposed


def provision_readonly(connection, username: str, password: str, database: str) -> None:
    if username in {"postgres", "cloudsqladmin", os.getenv("PGUSER", "postgres")}:
        raise ValueError("Serving must use a dedicated non-administrator database user")
    with connection.transaction():
        if connection.execute("SELECT current_user").fetchone()[0] == username:
            raise ValueError("Serving must use a dedicated non-administrator database user")
        exists = connection.execute("SELECT oid, rolsuper, rolreplication, rolbypassrls FROM pg_roles WHERE rolname=%s", (username,)).fetchone()
        if exists:
            role_oid = exists[0]
            if any(exists[1:]):
                raise ValueError("Existing serving role has elevated attributes; choose a dedicated role")
            # ALTER ROLE alone does not remove inherited privileges or object
            # ownership. Refuse to repurpose an existing owner/member account.
            membership = connection.execute(
                "SELECT 1 FROM pg_auth_members WHERE member=%s LIMIT 1", (role_oid,),
            ).fetchone()
            ownership = connection.execute(
                """SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE c.relowner=%s AND n.nspname='public' AND c.relname IN ('documents','chunks')
                   UNION ALL SELECT 1 FROM pg_namespace WHERE nspname='public' AND nspowner=%s
                   UNION ALL SELECT 1 FROM pg_database WHERE datname=%s AND datdba=%s
                   LIMIT 1""", (role_oid, role_oid, database, role_oid),
            ).fetchone()
            if membership or ownership:
                raise ValueError("Existing serving role has role memberships or owns protected database objects; choose a dedicated role")
        action = "ALTER ROLE" if exists else "CREATE ROLE"
        # PostgreSQL defaults newly created roles to NOSUPERUSER,
        # NOREPLICATION and NOBYPASSRLS. Existing unsafe roles were rejected
        # above. Repeating those clauses on ALTER requires a real superuser,
        # which the Cloud SQL administration account intentionally is not.
        connection.execute(sql.SQL(action + " {} LOGIN NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD {}").format(
            sql.Identifier(username), sql.Literal(password)))
        connection.execute(sql.SQL("REVOKE CREATE ON DATABASE {} FROM {}").format(sql.Identifier(database), sql.Identifier(username)))
        connection.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(database), sql.Identifier(username)))
        connection.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(sql.Identifier(username)))
        connection.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(username)))
        connection.execute(sql.SQL("REVOKE ALL ON public.documents, public.chunks FROM {}").format(sql.Identifier(username)))
        connection.execute(sql.SQL("GRANT SELECT ON public.documents, public.chunks TO {}").format(sql.Identifier(username)))
        connection.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only=on").format(sql.Identifier(username)))
        effective_write = connection.execute(
            """SELECT has_table_privilege(%s, 'public.documents', 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                   OR has_table_privilege(%s, 'public.chunks', 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                   OR has_schema_privilege(%s, 'public', 'CREATE')
                   OR has_database_privilege(%s, %s, 'CREATE')""",
            (username, username, username, username, database),
        ).fetchone()[0]
        if effective_write:
            raise ValueError("Serving role still has effective write privileges through shared grants; fix database grants before deployment")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=os.getenv("GCP_PROJECT"))
    parser.add_argument("--readonly-user", default="bridgewatch_search")
    parser.add_argument("--api-secret", default="bridgewatch-api-db-password")
    parser.add_argument("--pipeline-secret", default="bridgewatch-pipeline-db-password")
    parser.add_argument("--secrets-only", action="store_true", help="Create secrets without claiming the SQL role is ready")
    args = parser.parse_args(argv)
    if not args.project or not os.getenv("PGPASSWORD"):
        parser.error("GCP_PROJECT and administrator PGPASSWORD are required")
    client = secretmanager.SecretManagerServiceClient()
    ensure_secret(client, args.project, args.pipeline_secret, os.environ["PGPASSWORD"].encode(), require_match=True)
    api_password = ensure_secret(client, args.project, args.api_secret, ("Aa1!" + secrets.token_urlsafe(40)).encode()).decode()
    if args.secrets_only:
        print("Secrets prepared; database role has not been provisioned.")
        return 0
    database = os.environ["PGDATABASE"]
    with psycopg.connect("", autocommit=True, connect_timeout=15) as connection:
        provision_readonly(connection, args.readonly_user, api_password, database)
    print(f"SELECT-only serving role {args.readonly_user} provisioned; password is stored in Secret Manager.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
