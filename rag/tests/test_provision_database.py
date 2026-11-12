"""Database provisioning must not mistake a writable account for serving access."""

import contextlib
import os
import uuid
from types import SimpleNamespace

import psycopg
from psycopg import sql
import pytest
from google.api_core.exceptions import NotFound

import provision_database


class SecretClient:
    def __init__(self, existing=None):
        self.existing = existing
        self.created = []
        self.added = []

    def access_secret_version(self, request):
        if self.existing is None:
            raise NotFound("not present")
        return SimpleNamespace(payload=SimpleNamespace(data=self.existing))

    def get_secret(self, request):
        raise NotFound("not present")

    def create_secret(self, request):
        self.created.append(request)

    def add_secret_version(self, request):
        self.added.append(request)


def test_secret_reuse_cannot_silently_change_database_password(capsys):
    client = SecretClient(b"existing-private-value")
    with pytest.raises(ValueError, match="rotate it explicitly") as error:
        provision_database.ensure_secret(client, "project", "db-password", b"new-private-value", require_match=True)
    assert "existing-private-value" not in str(error.value)
    assert "new-private-value" not in str(error.value)
    assert not client.added
    assert not capsys.readouterr().out


def test_secrets_only_does_not_claim_database_provisioning(monkeypatch, capsys):
    client = SecretClient()
    monkeypatch.setenv("PGPASSWORD", "administrator-private-value")
    monkeypatch.setattr(provision_database.secretmanager, "SecretManagerServiceClient", lambda: client)
    monkeypatch.setattr(provision_database.psycopg, "connect", lambda *a, **k: pytest.fail("secrets-only connected to SQL"))
    assert provision_database.main(["--project", "test", "--secrets-only"]) == 0
    output = capsys.readouterr().out
    assert "has not been provisioned" in output
    assert "administrator-private-value" not in output
    assert len(client.created) == len(client.added) == 2


@contextlib.contextmanager
def temporary_roles(connection, *names):
    try:
        yield
    finally:
        for name in names:
            if connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (name,)).fetchone():
                connection.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
                connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


@pytest.fixture
def local_role_mutations():
    if os.getenv("BRIDGEWATCH_TEST_ROLE_MUTATIONS") != "1":
        pytest.skip("Role mutation tests require explicit local-only opt-in")
    if os.getenv("PGDATABASE") != "bridgewatch_test" or os.getenv("PGPORT") != "55432":
        pytest.skip("Role mutation tests only run against the isolated local database")
    with psycopg.connect("", autocommit=True) as connection:
        if connection.execute("SHOW is_superuser").fetchone()[0] != "on":
            pytest.skip("Local role mutation tests require the isolated test administrator")


@pytest.mark.live
@pytest.mark.parametrize("previously_writable", [False, True])
def test_serving_role_cannot_write_even_after_disabling_readonly(previously_writable, local_role_mutations):
    """Use only the explicitly selected local test database, not cloud evidence."""
    username = "bw_select_test_" + uuid.uuid4().hex[:12]
    with psycopg.connect("", autocommit=True) as admin:
        database = admin.execute("SELECT current_database()").fetchone()[0]
        with temporary_roles(admin, username):
            if previously_writable:
                admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(username)))
                admin.execute(sql.SQL("GRANT ALL ON public.documents, public.chunks TO {}").format(sql.Identifier(username)))
                admin.execute(sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(sql.Identifier(username)))
                admin.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(database), sql.Identifier(username)))
            provision_database.provision_readonly(admin, username, "local-test-password", database)
            with psycopg.connect("", user=username, password="local-test-password", autocommit=True) as serving:
                assert serving.execute("SHOW default_transaction_read_only").fetchone()[0] == "on"
                serving.execute("SET default_transaction_read_only=off")
                assert serving.execute("SELECT count(*) FROM public.documents").fetchone()[0] >= 0
                for statement in (
                    "DELETE FROM public.documents WHERE false",
                    "INSERT INTO public.chunks(document_id,position,content,input_hash,embedding_model,embedding) "
                    "SELECT document_id,position,content,input_hash,embedding_model,embedding FROM public.chunks WHERE false",
                ):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        serving.execute(statement)


@pytest.mark.live
def test_existing_role_membership_is_rejected_before_privileges_change(local_role_mutations):
    username = "bw_member_test_" + uuid.uuid4().hex[:12]
    parent = "bw_parent_test_" + uuid.uuid4().hex[:12]
    with psycopg.connect("", autocommit=True) as admin:
        database = admin.execute("SELECT current_database()").fetchone()[0]
        with temporary_roles(admin, username, parent):
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(username)))
            admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(parent)))
            admin.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(parent), sql.Identifier(username)))
            with pytest.raises(ValueError, match="memberships"):
                provision_database.provision_readonly(admin, username, "local-test-password", database)
            assert admin.execute("SELECT pg_has_role(%s,%s,'MEMBER')", (username, parent)).fetchone()[0]
