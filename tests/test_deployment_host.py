"""
Unit tests for production deployment host boundary, typed config validation,
static SPA serving, loopback health probe, and sanitized migration/healthcheck CLIs.

Runs without PostgreSQL.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock

from cryptography.fernet import Fernet
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from backend.hosts.config import AppSettings, HealthcheckSettings, MigrateSettings
from backend.hosts.production import create_app


def _load_deployment_modules():
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("psycopg2")
    from backend.access import deployment_access
    from backend.hosts import healthcheck, migrate

    return deployment_access, healthcheck, migrate


def _valid_app_env(**overrides: str) -> dict[str, str]:
    env = {
        "POSTGRES_HOST": "db",
        "POSTGRES_PORT": "5432",
        "POSTGRES_DATABASE": "budget_app",
        "POSTGRES_USER": "budget_app_user",
        "POSTGRES_PASSWORD": "app_password_123",
        "APP_PORT": "8000",
        "AUTH_MODE": "none",
        "PLAID_ENVIRONMENT": "Sandbox",
    }
    env.update(overrides)
    return env


def _valid_migrate_env(**overrides: str) -> dict[str, str]:
    env = {
        "POSTGRES_HOST": "db",
        "POSTGRES_PORT": "5432",
        "POSTGRES_DATABASE": "budget_app",
        "POSTGRES_ADMIN_USER": "budget_admin",
        "POSTGRES_ADMIN_PASSWORD": "admin_password_123",
        "POSTGRES_APP_USER": "budget_app_user",
        "POSTGRES_APP_PASSWORD": "app_password_123",
    }
    env.update(overrides)
    return env


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


def test_app_settings_accepts_valid_minimal_env():
    settings = AppSettings.from_env(_valid_app_env())
    assert settings.postgres_host == "db"
    assert settings.postgres_port == 5432
    assert settings.auth_mode == "none"
    assert settings.enable_api_docs is False
    assert settings.plaid_token_encryption_key is None


def test_app_settings_rejects_admin_password_in_runtime():
    with pytest.raises(ValueError, match="POSTGRES_ADMIN_PASSWORD"):
        AppSettings.from_env(_valid_app_env(POSTGRES_ADMIN_PASSWORD="leaked"))


@pytest.mark.parametrize("bad_host", ["", "http://db", "db:5432", "db/path", "bad host", "a..b"])
def test_app_settings_rejects_invalid_hostname(bad_host: str):
    with pytest.raises(ValidationError):
        AppSettings.from_env(_valid_app_env(POSTGRES_HOST=bad_host))


@pytest.mark.parametrize(
    "bad_origin",
    ["https://budget.ts.net/", "ftp://budget.ts.net", "https://budget.ts.net/sub", "not-a-url"],
)
def test_app_settings_rejects_invalid_public_origin(bad_origin: str):
    with pytest.raises(ValidationError):
        AppSettings.from_env(_valid_app_env(PUBLIC_ORIGIN=bad_origin))


def test_app_settings_accepts_clean_origin_and_fernet_key():
    key = Fernet.generate_key().decode("utf-8")
    settings = AppSettings.from_env(
        _valid_app_env(
            PUBLIC_ORIGIN="https://budget.tail1234.ts.net",
            PLAID_CLIENT_ID="cid",
            PLAID_SECRET="csec",
            PLAID_TOKEN_ENCRYPTION_KEY=key,
        )
    )
    assert settings.public_origin == "https://budget.tail1234.ts.net"
    assert settings.plaid_token_encryption_key is not None


def test_app_settings_rejects_unpaired_plaid_credentials():
    with pytest.raises(ValidationError):
        AppSettings.from_env(_valid_app_env(PLAID_CLIENT_ID="cid"))
    with pytest.raises(ValidationError):
        AppSettings.from_env(_valid_app_env(PLAID_SECRET="csec"))


def test_app_settings_rejects_bad_fernet_key():
    with pytest.raises(ValidationError):
        AppSettings.from_env(_valid_app_env(PLAID_TOKEN_ENCRYPTION_KEY="not-a-valid-key"))


def test_app_settings_rejects_unsupported_auth_mode():
    with pytest.raises(ValidationError):
        AppSettings.from_env(_valid_app_env(AUTH_MODE="oidc"))


def test_app_settings_tailscale_header_allowlist_rules():
    # AUTH_MODE=tailscale_header requires non-empty allowlist
    with pytest.raises(ValidationError):
        AppSettings.from_env(_valid_app_env(AUTH_MODE="tailscale_header"))
    # AUTH_MODE=none rejects non-empty allowlist (mutually exclusive)
    with pytest.raises(ValidationError):
        AppSettings.from_env(
            _valid_app_env(AUTH_MODE="none", TAILSCALE_ALLOWED_LOGINS="owner@example.ts.net")
        )
    # Invalid login entry rejected
    with pytest.raises(ValidationError):
        AppSettings.from_env(
            _valid_app_env(AUTH_MODE="tailscale_header", TAILSCALE_ALLOWED_LOGINS="bad login!")
        )
    # Normalized lowercase, trimmed, deduplicated
    settings = AppSettings.from_env(
        _valid_app_env(
            AUTH_MODE="tailscale_header",
            TAILSCALE_ALLOWED_LOGINS=" Owner@Example.ts.net , other@example.ts.net, owner@example.ts.net ",
        )
    )
    assert settings.tailscale_allowed_logins == ("owner@example.ts.net", "other@example.ts.net")


def test_migrate_settings_rejects_same_admin_and_app_role():
    with pytest.raises(ValidationError):
        MigrateSettings.from_env(
            _valid_migrate_env(POSTGRES_APP_USER="budget_admin")
        )


def test_healthcheck_settings_rejects_invalid_port():
    with pytest.raises(ValidationError):
        HealthcheckSettings.from_env(_valid_app_env(APP_PORT="99999"))


# ---------------------------------------------------------------------------
# Production app factory & SPA serving
# ---------------------------------------------------------------------------


def _sample_router_registrar(app: FastAPI) -> None:
    api = APIRouter(prefix="/api")

    @api.get("/health")
    async def api_health():
        return {"status": "ok"}

    @api.get("/accounts/")
    async def api_accounts():
        return [{"name": "Checking"}]

    app.include_router(api)


def test_create_app_serves_api_static_and_spa_fallback_without_route_collision(tmp_path: Path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>root</html>", encoding="utf-8")
    (static_dir / "200.html").write_text("<html>spa</html>", encoding="utf-8")
    (static_dir / "asset.txt").write_text("static-ok", encoding="utf-8")
    accounts_dir = static_dir / "accounts"
    accounts_dir.mkdir()
    (accounts_dir / "index.html").write_text("<html>accounts-page</html>", encoding="utf-8")

    # Outside file to prove traversal is blocked
    (tmp_path / "secret.txt").write_text("top-secret", encoding="utf-8")

    settings = AppSettings.from_env(_valid_app_env(STATIC_DIR=str(static_dir)))
    app = create_app(settings=settings, router_registrar=_sample_router_registrar)
    client = TestClient(app)

    # API routes
    health_res = client.get("/api/health")
    assert health_res.status_code == 200
    assert health_res.json() == {"status": "ok"}
    assert health_res.headers["X-Content-Type-Options"] == "nosniff"
    assert health_res.headers["X-Frame-Options"] == "DENY"
    assert health_res.headers["Referrer-Policy"] == "same-origin"

    accounts_api = client.get("/api/accounts/")
    assert accounts_api.status_code == 200
    assert accounts_api.json() == [{"name": "Checking"}]

    # Unknown API routes return JSON 404 (never SPA HTML)
    for method, path in (
        ("GET", "/api"),
        ("GET", "/api/"),
        ("GET", "/api/does-not-exist"),
        ("GET", "/api/accounts/nonexistent/sub"),
        ("POST", "/api/does-not-exist"),
    ):
        res = client.request(method, path)
        assert res.status_code == 404, f"{method} {path} returned {res.status_code}"
        assert "application/json" in res.headers.get("content-type", "")
        assert "text/html" not in res.headers.get("content-type", "")
        assert "detail" in res.json()

    # Docs disabled by default
    assert client.get("/api/docs").status_code == 404
    assert client.get("/api/openapi.json").status_code == 404

    # Frontend routes do not collide with /api/accounts/
    assert client.get("/").text == "<html>root</html>"
    assert client.get("/accounts").text == "<html>accounts-page</html>"
    assert client.get("/dashboard").text == "<html>spa</html>"
    assert client.get("/asset.txt").text == "static-ok"

    # Path traversal blocked (never serves ../secret.txt)
    traversal = client.get("/../secret.txt")
    assert "top-secret" not in traversal.text


def test_create_app_enforces_tailscale_user_login_allowlist(tmp_path: Path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>root</html>", encoding="utf-8")

    settings = AppSettings.from_env(
        _valid_app_env(
            STATIC_DIR=str(static_dir),
            AUTH_MODE="tailscale_header",
            TAILSCALE_ALLOWED_LOGINS="owner@example.ts.net",
        )
    )
    app = create_app(settings=settings, router_registrar=_sample_router_registrar)
    client = TestClient(app)

    # /api/health remains exempt for loopback healthchecks
    assert client.get("/api/health").status_code == 200

    # Missing header -> 403 JSON with security headers on both API and SPA
    for path in ("/", "/accounts", "/api/accounts/", "/api/does-not-exist"):
        res = client.get(path)
        assert res.status_code == 403, f"{path} returned {res.status_code}"
        assert res.json() == {"detail": "Forbidden"}
        assert res.headers["X-Content-Type-Options"] == "nosniff"
        assert res.headers["X-Frame-Options"] == "DENY"

    # Disallowed user -> 403
    denied = client.get(
        "/api/accounts/", headers={"Tailscale-User-Login": "intruder@example.ts.net"}
    )
    assert denied.status_code == 403

    # Duplicate/ambiguous Tailscale-User-Login headers -> 403 even if one matches allowlist
    dup_headers = [
        ("Tailscale-User-Login", "owner@example.ts.net"),
        ("Tailscale-User-Login", "intruder@example.ts.net"),
    ]
    assert client.get("/api/accounts/", headers=dup_headers).status_code == 403
    dup_same = [
        ("Tailscale-User-Login", "owner@example.ts.net"),
        ("Tailscale-User-Login", "owner@example.ts.net"),
    ]
    assert client.get("/api/accounts/", headers=dup_same).status_code == 403

    # Allowed user (case-insensitive / trimmed) -> 200 on API and SPA, JSON 404 on unknown API
    allowed_headers = {"Tailscale-User-Login": " Owner@Example.TS.Net "}
    assert client.get("/api/accounts/", headers=allowed_headers).status_code == 200
    assert client.get("/", headers=allowed_headers).status_code == 200
    missing = client.get("/api/does-not-exist", headers=allowed_headers)
    assert missing.status_code == 404
    assert "application/json" in missing.headers.get("content-type", "")


# ---------------------------------------------------------------------------
# Loopback HTTP probe
# ---------------------------------------------------------------------------


def _start_test_server(handler_cls: type[BaseHTTPRequestHandler]):
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def test_probe_loopback_http_accepts_200_ok_and_ignores_proxy(monkeypatch: pytest.MonkeyPatch):
    deployment_access, _, _ = _load_deployment_modules()

    class OkHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"status": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    server, port = _start_test_server(OkHandler)
    try:
        ok, reason = deployment_access.probe_loopback_http(f"http://127.0.0.1:{port}/api/health")
        assert ok is True
        assert reason == "ok"
    finally:
        server.shutdown()
        server.server_close()


def test_probe_loopback_http_rejects_redirect():
    deployment_access, _, _ = _load_deployment_modules()

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "/other")
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server, port = _start_test_server(RedirectHandler)
    try:
        ok, reason = deployment_access.probe_loopback_http(f"http://127.0.0.1:{port}/api/health")
        assert ok is False
        assert "302" in reason
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Sanitized CLI failure handling
# ---------------------------------------------------------------------------


def test_migrate_sanitizes_errors_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    deployment_access, _, migrate = _load_deployment_modules()
    secret = "SUPER_SECRET_ADMIN_PW_XYZ"
    env = _valid_migrate_env(POSTGRES_ADMIN_PASSWORD=secret)

    fake_engine = MagicMock()
    monkeypatch.setattr(deployment_access, "create_db_engine", lambda **_: fake_engine)

    def boom(_engine):
        raise RuntimeError(f"SELECT password='{secret}' failed")

    monkeypatch.setattr(deployment_access, "run_migrations_and_seed", boom)

    code = migrate.run_migrate(env)
    captured = capsys.readouterr()
    assert code == 1
    assert secret not in captured.err
    assert secret not in captured.out
    assert "SELECT" not in captured.err
    fake_engine.dispose.assert_called_once()


def test_migrate_success_path(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    deployment_access, _, migrate = _load_deployment_modules()
    fake_engine = MagicMock()
    monkeypatch.setattr(deployment_access, "create_db_engine", lambda **_: fake_engine)
    monkeypatch.setattr(deployment_access, "run_migrations_and_seed", lambda _e: ["migrate_review_state"])
    monkeypatch.setattr(deployment_access, "ensure_app_role_and_grants", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        deployment_access,
        "verify_app_role_least_privilege",
        lambda *_a, **_kw: deployment_access.RoleVerificationResult(ok=True, issues=()),
    )
    monkeypatch.setattr(
        deployment_access,
        "check_database_readiness",
        lambda _e: deployment_access.DatabaseReadiness(
            ok=True,
            schema_revision=deployment_access.SCHEMA_REVISION,
            missing_tables=(),
            missing_columns=(),
        ),
    )

    code = migrate.run_migrate(_valid_migrate_env())
    captured = capsys.readouterr()
    assert code == 0
    assert "Migration complete" in captured.out
    fake_engine.dispose.assert_called_once()


def test_healthcheck_success_and_failure_paths(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    deployment_access, healthcheck, _ = _load_deployment_modules()
    fake_engine = MagicMock()
    monkeypatch.setattr(deployment_access, "create_db_engine", lambda **_: fake_engine)
    monkeypatch.setattr(deployment_access, "probe_loopback_http", lambda _url: (True, "ok"))
    monkeypatch.setattr(
        deployment_access,
        "check_database_readiness",
        lambda _e: deployment_access.DatabaseReadiness(
            ok=True,
            schema_revision=deployment_access.SCHEMA_REVISION,
            missing_tables=(),
            missing_columns=(),
        ),
    )
    assert healthcheck.run_healthcheck(_valid_app_env()) == 0

    monkeypatch.setattr(deployment_access, "probe_loopback_http", lambda _url: (False, "conn refused"))
    assert healthcheck.run_healthcheck(_valid_app_env()) == 1
    assert "HTTP probe" in capsys.readouterr().err

    # When AUTH_MODE=tailscale_header, healthcheck also verifies protected endpoint returns 403
    monkeypatch.setattr(deployment_access, "probe_loopback_http", lambda _url: (True, "ok"))
    monkeypatch.setattr(
        deployment_access,
        "probe_loopback_status",
        lambda _url, expected_status: (False, "expected HTTP 403, got 200"),
    )
    assert healthcheck.run_healthcheck(_valid_app_env(AUTH_MODE="tailscale_header")) == 1
    assert "auth guard probe" in capsys.readouterr().err

    monkeypatch.setattr(
        deployment_access,
        "probe_loopback_status",
        lambda _url, expected_status: (expected_status == 403, "ok"),
    )
    assert healthcheck.run_healthcheck(_valid_app_env(AUTH_MODE="tailscale_header")) == 0
