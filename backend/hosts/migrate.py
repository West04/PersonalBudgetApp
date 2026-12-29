"""
One-shot CLI host for database migrations, default data seeding, and
least-privilege application role provisioning/verification.

Fails cleanly with sanitized stderr output (never prints SQL, parameters,
or secrets).

Usage:
    python -m backend.hosts.migrate
"""

from __future__ import annotations

import sys
from typing import Mapping

from pydantic import ValidationError

from .config import MigrateSettings


def _format_validation_error(exc: ValidationError) -> str:
    fields = ", ".join(
        ".".join(str(part) for part in err["loc"]) or "config"
        for err in exc.errors()
    )
    return f"Invalid migration configuration ({fields})."


def run_migrate(env: Mapping[str, str] | None = None) -> int:
    try:
        settings = MigrateSettings.from_env(env)
    except ValidationError as exc:
        print(_format_validation_error(exc), file=sys.stderr)
        return 1
    except ValueError:
        print("Invalid migration configuration.", file=sys.stderr)
        return 1

    engine = None
    try:
        from ..access import deployment_access

        engine = deployment_access.create_db_engine(
            host=settings.postgres_host,
            port=settings.postgres_port,
            database=settings.postgres_database,
            user=settings.postgres_admin_user,
            password=settings.postgres_admin_password.get_secret_value(),
        )
    except Exception:
        print("Migration failed during database engine initialization.", file=sys.stderr)
        return 1

    try:
        with deployment_access.migration_lock(engine):
            applied = deployment_access.run_migrations_and_seed(engine)
            deployment_access.ensure_app_role_and_grants(
                engine,
                database=settings.postgres_database,
                admin_user=settings.postgres_admin_user,
                app_user=settings.postgres_app_user,
                app_password=settings.postgres_app_password.get_secret_value(),
            )
            verification = deployment_access.verify_app_role_least_privilege(
                engine,
                app_user=settings.postgres_app_user,
            )
            if not verification.ok:
                print(
                    f"Migration failed least-privilege verification: {'; '.join(verification.issues)}.",
                    file=sys.stderr,
                )
                return 1

            readiness = deployment_access.check_database_readiness(engine)
            if not readiness.ok:
                print("Migration failed schema readiness verification.", file=sys.stderr)
                return 1

        print(
            f"Migration complete (revision={readiness.schema_revision}, "
            f"applied={len(applied)})."
        )
        return 0
    except Exception:
        print("Migration failed during schema, seed or role verification.", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


def main() -> None:
    raise SystemExit(run_migrate())


if __name__ == "__main__":
    main()
