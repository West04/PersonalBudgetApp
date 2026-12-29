"""
In-container healthcheck CLI.

Verifies:
1. Loopback HTTP GET http://127.0.0.1:<APP_PORT>/api/health returns 200 and
   {"status": "ok"} without honoring proxy env vars or following redirects.
2. PostgreSQL connectivity and expected schema tables/columns using the
   least-privilege app role credentials.

Usage:
    python -m backend.hosts.healthcheck
"""

from __future__ import annotations

import sys
from typing import Mapping

from pydantic import ValidationError

from .config import HealthcheckSettings


def run_healthcheck(env: Mapping[str, str] | None = None) -> int:
    try:
        settings = HealthcheckSettings.from_env(env)
    except (ValidationError, ValueError):
        print("Healthcheck failed: invalid runtime configuration.", file=sys.stderr)
        return 1

    engine = None
    try:
        from ..access import deployment_access

        health_url = f"http://127.0.0.1:{settings.app_port}/api/health"
        http_ok, http_reason = deployment_access.probe_loopback_http(health_url)
        if not http_ok:
            print(f"Healthcheck failed: HTTP probe ({http_reason}).", file=sys.stderr)
            return 1

        if settings.auth_mode == "tailscale_header":
            protected_url = f"http://127.0.0.1:{settings.app_port}/api/accounts/"
            auth_ok, auth_reason = deployment_access.probe_loopback_status(
                protected_url, expected_status=403, host=settings.public_origin.split("://", 1)[1]
            )
            if not auth_ok:
                print(f"Healthcheck failed: auth guard probe ({auth_reason}).", file=sys.stderr)
                return 1

        engine = deployment_access.create_db_engine(
            host=settings.postgres_host,
            port=settings.postgres_port,
            database=settings.postgres_database,
            user=settings.postgres_user,
            password=settings.postgres_password.get_secret_value(),
            pool_pre_ping=False,
        )
        if not deployment_access.verify_app_role_least_privilege(engine, app_user=settings.postgres_user).ok:
            print("Healthcheck failed: unsafe database role.", file=sys.stderr)
            return 1
        readiness = deployment_access.check_database_readiness(engine)
        if not readiness.ok:
            if readiness.error:
                print(f"Healthcheck failed: {readiness.error}.", file=sys.stderr)
            else:
                print("Healthcheck failed: database schema incomplete.", file=sys.stderr)
            return 1
        return 0
    except Exception:
        print("Healthcheck failed: runtime probe error.", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


def main() -> None:
    raise SystemExit(run_healthcheck())


if __name__ == "__main__":
    main()
