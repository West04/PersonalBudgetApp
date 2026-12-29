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

from dataclasses import dataclass
import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from psycopg2 import sql
from sqlalchemy import Engine, create_engine, text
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

EXPECTED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("transactions", "is_reviewed"),
    ("transactions", "is_cleared"),
    ("transactions", "is_reconciled"),
    ("transactions", "merchant"),
    ("transactions", "is_merchant_overridden"),
    ("transactions", "category_source"),
    ("transactions", "plaid_reconciliation_conflict_amount"),
    ("transactions", "plaid_reconciliation_conflict_at"),
    ("accounts", "last_reconciled_date"),
    ("accounts", "last_reconciled_balance"),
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
    return create_engine(url, pool_pre_ping=pool_pre_ping)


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
    raw_conn = engine.raw_connection()
    try:
        raw_conn.autocommit = False
        with raw_conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s;", (app_user,))
            exists = cur.fetchone() is not None

            role_id = sql.Identifier(app_user)
            db_id = sql.Identifier(database)
            admin_id = sql.Identifier(admin_user)

            if exists:
                _exec_psycopg(
                    cur,
                    sql.SQL(
                        "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB "
                        "NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %s"
                    ).format(role_id),
                    (app_password,),
                )
            else:
                _exec_psycopg(
                    cur,
                    sql.SQL(
                        "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB "
                        "NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %s"
                    ).format(role_id),
                    (app_password,),
                )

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
                    "GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {}"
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
                    "GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {}"
                ).format(admin_id, role_id),
            )
        raw_conn.commit()
    except Exception:
        raw_conn.rollback()
        raise DeploymentAccessError("Failed to provision least-privilege application role.") from None
    finally:
        raw_conn.close()


def verify_app_role_least_privilege(engine: Engine, *, app_user: str) -> RoleVerificationResult:
    """Verify the app role exists, has no elevated flags, and holds DML-only grants."""
    issues: list[str] = []
    with engine.connect() as conn:
        role_row = conn.execute(
            text(
                "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
                "rolreplication, rolbypassrls "
                "FROM pg_roles WHERE rolname = :role_name;"
            ),
            {"role_name": app_user},
        ).fetchone()

        if role_row is None:
            return RoleVerificationResult(ok=False, issues=("app role does not exist",))

        can_login, is_super, is_createdb, is_createrole, is_repl, is_bypassrls = role_row
        if not can_login:
            issues.append("app role lacks LOGIN")
        if is_super:
            issues.append("app role must not be SUPERUSER")
        if is_createdb:
            issues.append("app role must not have CREATEDB")
        if is_createrole:
            issues.append("app role must not have CREATEROLE")
        if is_repl:
            issues.append("app role must not have REPLICATION")
        if is_bypassrls:
            issues.append("app role must not have BYPASSRLS")

        has_schema_usage = conn.execute(
            text("SELECT has_schema_privilege(:role_name, 'public', 'USAGE');"),
            {"role_name": app_user},
        ).scalar()
        if not has_schema_usage:
            issues.append("app role lacks USAGE on schema public")

        has_schema_create = conn.execute(
            text("SELECT has_schema_privilege(:role_name, 'public', 'CREATE');"),
            {"role_name": app_user},
        ).scalar()
        if has_schema_create:
            issues.append("app role must not have CREATE on schema public")

        for table in EXPECTED_TABLES:
            qualified = f"public.{table}"
            for privilege in _TABLE_PRIVILEGES:
                has_priv = conn.execute(
                    text("SELECT has_table_privilege(:role_name, :tbl, :priv);"),
                    {"role_name": app_user, "tbl": qualified, "priv": privilege},
                ).scalar()
                if not has_priv:
                    issues.append(f"app role lacks {privilege} on {table}")

        sequence_rows = conn.execute(
            text(
                "SELECT sequence_name FROM information_schema.sequences "
                "WHERE sequence_schema = 'public';"
            )
        ).fetchall()
        for (seq_name,) in sequence_rows:
            qualified_seq = f"public.{seq_name}"
            for privilege in ("USAGE", "SELECT"):
                has_seq_priv = conn.execute(
                    text("SELECT has_sequence_privilege(:role_name, :seq, :priv);"),
                    {"role_name": app_user, "seq": qualified_seq, "priv": privilege},
                ).scalar()
                if not has_seq_priv:
                    issues.append(f"app role lacks {privilege} on sequence {seq_name}")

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
                    "WHERE table_schema = 'public';"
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
            body = response.read(4096)
    except HTTPError as exc:
        return False, f"unexpected HTTP status {exc.code}"
    except URLError:
        return False, "loopback HTTP connection failed"
    except OSError:
        return False, "loopback HTTP request failed"

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, "health response was not valid JSON"

    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return False, "health payload did not report status=ok"

    return True, "ok"


def probe_loopback_status(
    url: str, *, expected_status: int, timeout_seconds: float = 5.0
) -> tuple[bool, str]:
    """
    Perform a loopback HTTP GET probe ignoring proxy env vars and redirects,
    expecting an exact HTTP status code (e.g., 403 for auth fail-closed check).
    """
    opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
    request = Request(url, method="GET", headers={"Accept": "application/json"})
    actual_status: int | None = None
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            actual_status = int(getattr(response, "status", response.getcode()))
    except HTTPError as exc:
        actual_status = int(exc.code)
    except URLError:
        return False, "loopback HTTP connection failed"
    except OSError:
        return False, "loopback HTTP request failed"

    if actual_status != expected_status:
        return False, f"expected HTTP {expected_status}, got {actual_status}"
    return True, "ok"
