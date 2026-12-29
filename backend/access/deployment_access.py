"""
Concrete ResourceAccess module for production deployment infrastructure:
- PostgreSQL engine creation (URL-safe credential escaping)
- Schema creation, idempotent migration execution, and default data seeding
- Least-privilege application role provisioning and privilege verification
- Database connectivity & schema readiness checks
- Loopback HTTP probe ignoring proxy env vars and redirects

Keeps all SQL, SQLAlchemy driver calls, psycopg2 identifier quoting, and raw
network probing strictly inside backend/access/.
"""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass
from http.client import HTTPException
import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from psycopg2 import sql
from psycopg2.extensions import encrypt_password
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

from .. import models
from ..database import (
    migrate_budget_category_integrity,
    migrate_categorization_rules,
    migrate_merchant_state,
    migrate_ml_state,
    migrate_plaid_token_encryption,
    migrate_reconciliation_state,
    migrate_recurring_state,
    migrate_review_state,
    migrate_split_state,
    migrate_transaction_description_integrity,
)
from ..initial_data import init_db

SCHEMA_REVISION = "2026-10-09-plaid-token-encryption-v1"

EXPECTED_TABLES: tuple[str, ...] = (
    "category_groups",
    "categories",
    "transactions",
    "budgets",
    "plaid_items",
    "accounts",
    "csv_formats",
    "categorization_rules",
    "ml_model_metadata",
    "recurring_items",
    "transaction_splits",
)

EXPECTED_COLUMNS = tuple(
    (table.name, column.name)
    for table in models.Base.metadata.tables.values() for column in table.columns
)

_TABLE_PRIVILEGES: tuple[str, ...] = ("SELECT", "INSERT", "UPDATE", "DELETE")


@dataclass(frozen=True)
class DatabaseReadiness:
    ok: bool
    schema_revision: str
    missing_tables: tuple[str, ...]
    missing_columns: tuple[str, ...]
    error: str | None = None


@dataclass(frozen=True)
class RoleVerificationResult:
    ok: bool
    issues: tuple[str, ...]


class DeploymentAccessError(RuntimeError):
    """Sanitized deployment infrastructure error safe for stderr output."""


def create_db_engine(
    *,
    host: str,
    port: int,
    database: str,
    user: str,
    password: str,
    pool_pre_ping: bool = True,
) -> Engine:
    """Create a SQLAlchemy PostgreSQL engine with URL-safe credential encoding."""
    url = URL.create(
        drivername="postgresql+psycopg2",
        username=user,
        password=password,
        host=host,
        port=port,
        database=database,
    )
    return create_engine(url, pool_pre_ping=pool_pre_ping, hide_parameters=True,
                         connect_args={"connect_timeout": 4})


@contextmanager
def migration_lock(engine: Engine) -> Iterator[None]:
    # The legacy helpers open and commit their own connections. Hold a separate
    # transaction for the whole CLI so competing migrations cannot interleave.
    with engine.begin() as conn:
        if not conn.execute(text("SELECT pg_try_advisory_xact_lock(740291801)")).scalar_one():
            raise DeploymentAccessError("Another migration is running.")
        yield


def run_migrations_and_seed(engine: Engine) -> list[str]:
    """
    Create missing ORM tables, run all 10 idempotent PostgreSQL migrations in
    the exact order established by backend.main, and seed default categories.

    Returns the list of migration function names that reported changes.
    """
    models.Base.metadata.create_all(bind=engine)

    migrations = (
        ("migrate_review_state", migrate_review_state),
        ("migrate_reconciliation_state", migrate_reconciliation_state),
        ("migrate_merchant_state", migrate_merchant_state),
        ("migrate_categorization_rules", migrate_categorization_rules),
        ("migrate_ml_state", migrate_ml_state),
        ("migrate_recurring_state", migrate_recurring_state),
        ("migrate_split_state", migrate_split_state),
        ("migrate_budget_category_integrity", migrate_budget_category_integrity),
        ("migrate_transaction_description_integrity", migrate_transaction_description_integrity),
        ("migrate_plaid_token_encryption", migrate_plaid_token_encryption),
    )

    applied: list[str] = []
    for name, fn in migrations:
        if fn(engine):
            applied.append(name)

    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = session_factory()
    try:
        init_db(session)
    finally:
        session.close()

    return applied


def _exec_psycopg(cursor: Any, query: sql.Composed, params: tuple[Any, ...] = ()) -> None:
    cursor.execute(query, params)


def ensure_app_role_and_grants(
    engine: Engine,
    *,
    database: str,
    admin_user: str,
    app_user: str,
    app_password: str,
) -> None:
    """
    Ensure the least-privilege application role exists with no elevated flags,
    update its password, and grant DML-only access to the public schema.

    Uses psycopg2.sql composition on the raw DBAPI cursor so identifiers are
    safely quoted and passwords are never interpolated into raw SQL text.
    """
    if admin_user == app_user:
        raise DeploymentAccessError("Application and admin roles must differ.")
    try:
        with engine.begin() as conn:
            driver: Any = conn.connection.driver_connection
            with driver.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s;", (app_user,))
                exists = cur.fetchone() is not None

                role_id = sql.Identifier(app_user)
                db_id = sql.Identifier(database)
                admin_id = sql.Identifier(admin_user)

                verifier = encrypt_password(app_password, app_user, cur, "scram-sha-256")
                if exists:
                    _exec_psycopg(
                        cur,
                        sql.SQL(
                            "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB "
                            "NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %s"
                        ).format(role_id),
                        (verifier,),
                    )
                else:
                    _exec_psycopg(
                        cur,
                        sql.SQL(
                            "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB "
                            "NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %s"
                        ).format(role_id),
                        (verifier,),
                    )

                # This database is dedicated to this stack. PostgreSQL grants
                # TEMP to PUBLIC by default, even for newly created DML roles.
                _exec_psycopg(cur, sql.SQL("REVOKE TEMP ON DATABASE {} FROM PUBLIC").format(db_id))
                _exec_psycopg(
                    cur,
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(db_id, role_id),
                )
                _exec_psycopg(
                    cur,
                    sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role_id),
                )
                _exec_psycopg(
                    cur,
                    sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}").format(role_id),
                )
                _exec_psycopg(
                    cur,
                    sql.SQL(
                        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}"
                    ).format(role_id),
                )
                _exec_psycopg(
                    cur,
                    sql.SQL(
                        "REVOKE UPDATE ON ALL SEQUENCES IN SCHEMA public FROM {}"
                    ).format(role_id),
                )
                _exec_psycopg(
                    cur,
                    sql.SQL(
                        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}"
                    ).format(role_id),
                )
                _exec_psycopg(
                    cur,
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
                    ).format(admin_id, role_id),
                )
                _exec_psycopg(
                    cur,
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                        "REVOKE UPDATE ON SEQUENCES FROM {}"
                    ).format(admin_id, role_id),
                )
                _exec_psycopg(
                    cur,
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                        "GRANT USAGE, SELECT ON SEQUENCES TO {}"
                    ).format(admin_id, role_id),
                )
            if not _verify_role(conn, app_user).ok:
                raise DeploymentAccessError("Unsafe application role.")
    except Exception:
        raise DeploymentAccessError("Failed to provision least-privilege application role.") from None


def verify_app_role_least_privilege(engine: Engine, *, app_user: str) -> RoleVerificationResult:
    with engine.connect() as conn:
        return _verify_role(conn, app_user)


def _verify_role(conn: Connection, app_user: str) -> RoleVerificationResult:
    issues: list[str] = []
    params = {"role_name": app_user}
    role = conn.execute(text("""
        SELECT rolcanlogin, rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls,
               EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid),
               has_database_privilege(r.oid, current_database(), 'CONNECT'),
               has_database_privilege(r.oid, current_database(), 'CREATE, TEMP, CONNECT WITH GRANT OPTION'),
               has_schema_privilege(r.oid, 'public', 'USAGE'),
               EXISTS (SELECT FROM pg_namespace n WHERE has_schema_privilege(r.oid, n.oid, 'CREATE')),
               has_schema_privilege(r.oid, 'public', 'USAGE WITH GRANT OPTION')
          FROM pg_roles r WHERE rolname = :role_name
    """), params).first()
    if not role:
        return RoleVerificationResult(False, ("app role does not exist",))
    login, elevated, membership, connect, db_ddl, usage, schema_ddl, delegate = role
    if not login or elevated or membership:
        issues.append("invalid login, elevated role attributes or role membership")
    if not connect or not usage or db_ddl or schema_ddl or delegate:
        issues.append("unsafe database or schema privileges")

    # Inspect the catalogs by OID, including sequences invisible in the
    # restricted role's information_schema views, and column-only grants.
    tables = conn.execute(text("""
        SELECT c.relname,
               has_table_privilege(:role_name, c.oid, 'SELECT'),
               has_table_privilege(:role_name, c.oid, 'INSERT'),
               has_table_privilege(:role_name, c.oid, 'UPDATE'),
               has_table_privilege(:role_name, c.oid, 'DELETE'),
               has_table_privilege(:role_name, c.oid,
                   'TRUNCATE, TRIGGER, REFERENCES, MAINTAIN, DELETE WITH GRANT OPTION')
               OR has_any_column_privilege(:role_name, c.oid,
                   'REFERENCES, SELECT WITH GRANT OPTION, INSERT WITH GRANT OPTION, UPDATE WITH GRANT OPTION')
               OR c.relowner = (SELECT oid FROM pg_roles WHERE rolname = :role_name)
          FROM pg_class c
         WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','v','m','f')
    """), params).all()
    present = set()
    for table, select, insert, update, delete, excessive in tables:
        present.add(table)
        if excessive:
            issues.append("app role has forbidden table or column privileges")
        if table in EXPECTED_TABLES:
            for privilege, granted in zip(_TABLE_PRIVILEGES, (select, insert, update, delete)):
                if not granted:
                    issues.append(f"app role lacks {privilege} on {table}")
    if not present.issuperset(EXPECTED_TABLES):
        issues.append("expected tables missing")

    if conn.execute(text("""
        SELECT EXISTS (
            SELECT FROM pg_class c
             WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'S'
               AND (NOT has_sequence_privilege(:role_name, c.oid, 'USAGE')
                 OR NOT has_sequence_privilege(:role_name, c.oid, 'SELECT')
                 OR has_sequence_privilege(:role_name, c.oid,
                     'UPDATE, USAGE WITH GRANT OPTION, SELECT WITH GRANT OPTION'))
        )
    """), params).scalar_one():
        issues.append("app role must have only USAGE and SELECT on public sequences")
    return RoleVerificationResult(ok=not issues, issues=tuple(issues))


def check_database_readiness(engine: Engine) -> DatabaseReadiness:
    """
    Verify PostgreSQL connectivity and presence of all expected tables and
    migrated columns without returning sensitive row data or SQL details.
    """
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1;")).scalar()

            table_rows = conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE';"
                )
            ).fetchall()
            present_tables = {row[0] for row in table_rows}
            missing_tables = tuple(t for t in EXPECTED_TABLES if t not in present_tables)

            column_rows = conn.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public';"
                )
            ).fetchall()
            present_columns = {(row[0], row[1]) for row in column_rows}
            missing_columns = tuple(
                f"{tbl}.{col}" for tbl, col in EXPECTED_COLUMNS if (tbl, col) not in present_columns
            )

            ok = not missing_tables and not missing_columns
            return DatabaseReadiness(
                ok=ok,
                schema_revision=SCHEMA_REVISION,
                missing_tables=missing_tables,
                missing_columns=missing_columns,
            )
    except Exception:
        return DatabaseReadiness(
            ok=False,
            schema_revision=SCHEMA_REVISION,
            missing_tables=(),
            missing_columns=(),
            error="database connectivity or schema inspection failed",
        )


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def probe_loopback_http(url: str, *, timeout_seconds: float = 5.0) -> tuple[bool, str]:
    """
    Perform a loopback HTTP GET probe that ignores proxy environment variables
    and refuses to follow redirects. Expects HTTP 200 and JSON {"status": "ok"}.
    """
    opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
    request = Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            status_code = getattr(response, "status", response.getcode())
            if status_code != 200:
                return False, f"unexpected HTTP status {status_code}"
            body = response.read(4097)
            if len(body) > 4096:
                return False, "oversized health response"
    except HTTPError as exc:
        exc.close()
        return False, f"unexpected HTTP status {exc.code}"
    except URLError:
        return False, "loopback HTTP connection failed"
    except (OSError, HTTPException, ValueError):
        return False, "loopback HTTP request failed"

    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        return False, "health response was not valid JSON"

    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return False, "health payload did not report status=ok"

    return True, "ok"


def probe_loopback_status(
    url: str, *, expected_status: int, host: str, timeout_seconds: float = 5.0
) -> tuple[bool, str]:
    """
    Perform a loopback HTTP GET probe ignoring proxy env vars and redirects,
    expecting an exact HTTP status code (e.g., 403 for auth fail-closed check).
    """
    opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
    request = Request(url, method="GET", headers={"Accept": "application/json", "Host": host})
    actual_status: int | None = None
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            actual_status = int(getattr(response, "status", response.getcode()))
    except HTTPError as exc:
        exc.close()
        actual_status = int(exc.code)
    except URLError:
        return False, "loopback HTTP connection failed"
    except (OSError, HTTPException, ValueError):
        return False, "loopback HTTP request failed"

    if actual_status != expected_status:
        return False, f"expected HTTP {expected_status}, got {actual_status}"
    return True, "ok"
