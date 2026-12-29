"""Exercise real PG18 privilege checks only on the explicitly opted-in CI database."""

import os
from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from backend.access import deployment_access as access
from backend.hosts.config import MigrateSettings

pytestmark = pytest.mark.skipif(
    os.getenv("DEPLOYMENT_TEST_DB") != "budget_app_ci",
    reason="requires disposable postgres-integration database",
)


@pytest.fixture
def admin():
    config = MigrateSettings.from_env()
    assert config.postgres_database == "budget_app_ci"
    engine = access.create_db_engine(
        host=config.postgres_host, port=config.postgres_port, database=config.postgres_database,
        user=config.postgres_admin_user, password=config.postgres_admin_password.get_secret_value(),
    )
    try:
        yield engine, config
    finally:
        engine.dispose()


@pytest.mark.parametrize("change", [
    "GRANT pg_read_all_data TO {role} WITH INHERIT FALSE",
    "GRANT CREATE ON DATABASE budget_app_ci TO {role}",
    "GRANT TRUNCATE ON accounts TO {role}",
    "GRANT MAINTAIN ON categories TO {role}",
    "GRANT TRIGGER ON transactions TO {role}",
    "GRANT REFERENCES(name) ON accounts TO {role}",
    "GRANT UPDATE(name) ON accounts TO {role} WITH GRANT OPTION",
    "GRANT SELECT ON accounts TO {role} WITH GRANT OPTION",
    "REVOKE INSERT ON accounts FROM {role}",
    "REVOKE USAGE ON SEQUENCE test_seq FROM {role}",
    "REVOKE SELECT ON SEQUENCE test_seq FROM {role}",
    "GRANT UPDATE ON SEQUENCE test_seq TO {role}",
])
def test_role_drift(admin, change):
    engine, config = admin
    with engine.connect() as conn:
        # Exercise the same verifier against uncommitted changes, rolled back at exit.
        view = MagicMock()
        view.connect.side_effect = lambda: nullcontext(conn)
        conn.execute(text("CREATE SEQUENCE public.test_seq"))
        assert access.verify_app_role_least_privilege(view, app_user=config.postgres_app_user).ok
        conn.execute(text(change.format(role=config.postgres_app_user)))
        assert not access.verify_app_role_least_privilege(view, app_user=config.postgres_app_user).ok


def test_role_password_never_passed_to_sql(admin, monkeypatch):
    engine, config = admin
    seen = []
    execute = access._exec_psycopg

    def capture(cur, query, params=()):
        execute(cur, query, params)
        seen.append(cur.query)

    monkeypatch.setattr(access, "_exec_psycopg", capture)
    access.ensure_app_role_and_grants(
        engine, database=config.postgres_database, admin_user=config.postgres_admin_user,
        app_user=config.postgres_app_user, app_password=config.postgres_app_password.get_secret_value(),
    )
    assert any(b"SCRAM-SHA-256$" in statement for statement in seen)
    assert all(config.postgres_app_password.get_secret_value().encode() not in statement for statement in seen)


def test_readiness_checks_all_orm_columns(admin):
    engine, _ = admin
    with engine.connect() as conn:
        conn.execute(text("ALTER TABLE accounts RENAME name TO missing_name"))
        view = MagicMock()
        view.connect.return_value = nullcontext(conn)
        assert not access.check_database_readiness(view).ok


def test_overlapping_migrations_are_rejected_and_release_lock(admin):
    engine, _ = admin
    with access.migration_lock(engine):
        with pytest.raises(access.DeploymentAccessError):
            with access.migration_lock(engine):
                pytest.fail("second job entered migration section")
    with access.migration_lock(engine):
        assert access.run_migrations_and_seed(engine) == []


def test_restricted_login_and_sequence_default_grants(admin):
    engine, config = admin
    restricted = access.create_db_engine(
        host=config.postgres_host, port=config.postgres_port, database=config.postgres_database,
        user=config.postgres_app_user, password=config.postgres_app_password.get_secret_value(),
    )
    try:
        assert access.check_database_readiness(restricted).ok
        with engine.begin() as conn:
            conn.execute(text('CREATE SEQUENCE public."Test.Sequence"'))
        try:
            assert access.verify_app_role_least_privilege(restricted, app_user=config.postgres_app_user).ok
            with restricted.connect() as conn:
                assert conn.scalar(text("""SELECT nextval('public."Test.Sequence"')""")) == 1
        finally:
            with engine.begin() as conn:
                conn.execute(text('DROP SEQUENCE public."Test.Sequence"'))
    finally:
        restricted.dispose()
