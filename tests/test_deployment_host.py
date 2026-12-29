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
        "PUBLIC_ORIGIN": "http://testserver",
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
    monkeypatch.setattr(deployment_access, "verify_app_role_least_privilege",
                        lambda *_a, **_kw: deployment_access.RoleVerificationResult(ok=True, issues=()))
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
        lambda _url, expected_status, host: (False, "expected HTTP 403, got 200"),
    )
    assert healthcheck.run_healthcheck(_valid_app_env(AUTH_MODE="tailscale_header")) == 1
    assert "auth guard probe" in capsys.readouterr().err

    monkeypatch.setattr(
        deployment_access,
        "probe_loopback_status",
        lambda _url, expected_status, host: (expected_status == 403, "ok"),
    )
    assert healthcheck.run_healthcheck(_valid_app_env(AUTH_MODE="tailscale_header")) == 0


@pytest.mark.parametrize("mode", [None, "", " ", "NONE", "other"])
def test_auth_mode_must_be_explicit(mode):
    env = _valid_app_env()
    if mode is None:
        del env["AUTH_MODE"]
    else:
        env["AUTH_MODE"] = mode
    for model in (AppSettings, HealthcheckSettings):
        with pytest.raises(ValueError):
            model.from_env(env)


@pytest.mark.parametrize("entry", [
    "*", "*@example.org", "owner", "@example.org", "a@@example.org", ".a@example.org",
    "a..b@example.org", "a@localhost", "a@-bad.org", "a@bad-.org", "a@bad..org",
    "a@example.org\n", "a@example.org,\r\nb@example.org", "a@example.org,,b@example.org",
    "a@example.org, ", " , ", "a@bad_org.com",
])
def test_bad_login_entries_fail_closed(entry):
    with pytest.raises(ValidationError):
        AppSettings.from_env(_valid_app_env(AUTH_MODE="tailscale_header", TAILSCALE_ALLOWED_LOGINS=entry))


@pytest.mark.parametrize("origin", [
    "", "https://user:secret@example.org", "https://x:", "https://x:0", "https://x:65536",
    "https://x:no", "https://x#","https://x?", "https://x\nevil", "https://bad-.com",
    "https://bad host", "https://a..b", "https://" + "a"*64 + ".com",
])
def test_origin_is_an_exact_authority(origin):
    with pytest.raises(ValueError):
        AppSettings.from_env(_valid_app_env(PUBLIC_ORIGIN=origin))


def test_config_error_redaction():
    marker = "FAKE_PRIVATE_MARKER"
    for model, env in [
        (AppSettings, _valid_app_env(PLAID_CLIENT_ID=marker)),
        (AppSettings, _valid_app_env(PLAID_TOKEN_ENCRYPTION_KEY=marker)),
        (AppSettings, _valid_app_env(ENABLE_API_DOCS=marker)),
        (MigrateSettings, _valid_migrate_env(POSTGRES_ADMIN_PASSWORD=marker, POSTGRES_APP_USER="budget_admin")),
        (HealthcheckSettings, _valid_app_env(POSTGRES_PORT=marker)),
    ]:
        with pytest.raises(ValueError) as caught:
            model.from_env(env)
        assert marker not in str(caught.value)
        if isinstance(caught.value, ValidationError):
            assert marker not in caught.value.json()
            assert marker not in repr(caught.value.errors())


def test_reject_privileged_runtime_and_reused_password():
    with pytest.raises(ValueError):
        AppSettings.from_env(_valid_app_env(POSTGRES_ADMIN_USER="admin"))
    with pytest.raises(ValueError):
        MigrateSettings.from_env(_valid_migrate_env(POSTGRES_APP_PASSWORD="admin_password_123"))


def test_auth_guard_checks_raw_paths_and_ambiguous_values(tmp_path):
    env = _valid_app_env(AUTH_MODE="tailscale_header", TAILSCALE_ALLOWED_LOGINS="owner@host.test")
    client = TestClient(create_app(AppSettings.from_env(env), static_dir=tmp_path))
    assert client.head("/api/health").status_code == 200
    for path in ("/api/health/", "/api/health-foo", "/api%2fhealth", "/api/%68ealth",
                 "//api/health", "/api/health%3fignored", "/api/health%23x"):
        assert client.get("http://testserver" + path).status_code == 403, path
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"):
        assert client.request(method, "/api/health").status_code == 403
    for value in (b"", b"  ", b"owner@host.test, owner@host.test", b"\xff", b"owner@host.test\n"):
        assert client.get("/", headers=[(b"tailscale-user-login", value)]).status_code == 403


@pytest.mark.parametrize("mode", ["none", "tailscale_header"])
def test_enforce_host_and_origin_on_real_routes(mode):
    origin = "https://box.example.ts.net:8443"
    settings = AppSettings.from_env(_valid_app_env(
        AUTH_MODE=mode, TAILSCALE_ALLOWED_LOGINS="a@b.test" if mode != "none" else "",
        PUBLIC_ORIGIN=origin,
    ))

    def register(app):
        @app.api_route("/api/write", methods=["POST", "PUT", "PATCH", "DELETE"])
        def write():
            return {"ok": True}

    client = TestClient(create_app(settings, router_registrar=register), base_url=origin,
                        headers={"Tailscale-User-Login": "a@b.test"})
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        for headers in ([], [("Origin", "null")], [("Origin", "https://box.example.ts.net")],
                        [("Origin", "https://other.example.ts.net:8443")],
                        [("Origin", origin), ("Origin", origin)],
                        [("Origin", origin), ("Host", "box.example.ts.net")],
                        [("Origin", origin), ("Host", "box.example.ts.net:8443"), ("Host", "bad")]):
            assert client.request(method, "/api/write", headers=headers).status_code == 403
        assert client.request(method, "/api/write", headers={"Origin": origin}).status_code == 200


def test_spa_api_namespace_and_error_boundary(tmp_path, capsys, caplog):
    from fastapi import HTTPException
    static = tmp_path / "site"
    static.mkdir()
    (static / "index.html").write_text("SPA")
    (tmp_path / "private").write_text("PRIVATE")
    (static / "escape").symlink_to(tmp_path / "private")
    (static / "cycle").symlink_to(static / "cycle")

    def register(app):
        @app.get("/api/boom")
        def boom():
            raise RuntimeError("SELECT PRIVATE")

        @app.get("/api/handled")
        def handled():
            raise HTTPException(500, "PRIVATE")

        @app.get("/api/validate")
        def validate(number: int):
            return number

    client = TestClient(create_app(AppSettings.from_env(_valid_app_env()),
                                    static_dir=static, router_registrar=register))
    for path in ("/%2e%2e/private", "/a/%2e%2e/index.html", "/%5cprivate", "/escape",
                 "/cycle", "/%00", "/" + "a"*300):
        assert client.get(path).status_code == 404, path
    for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND"):
        for path in ("/api", "/api/", "/api/unknown", "/api%2Funknown"):
            res = client.request(method, path)
            assert res.status_code == 404, (path, method)
            assert res.headers["content-type"].startswith("application/json")
    for path, code in (("/", 200), ("/api/missing", 404), ("/api/boom", 500),
                       ("/api/handled", 500), ("/api/validate?number=PRIVATE", 422), ("/page", 405)):
        res = client.request("POST" if code == 405 else "GET", path,
                             headers={"Cookie": "x=PRIVATE", "Authorization": "Bearer PRIVATE"})
        assert res.status_code == code
        assert res.headers["x-frame-options"] == "DENY"
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["referrer-policy"] == "same-origin"
        assert "PRIVATE" not in res.text
    assert "PRIVATE" not in capsys.readouterr().err + caplog.text


def test_production_plaid_errors_are_private(monkeypatch, capsys, caplog):
    from backend.managers import plaid_account_sync_manager
    from backend.access import plaid_access
    client = TestClient(create_app(AppSettings.from_env(_valid_app_env())))
    marker = "PRIVATE_AUTH_MARKER"
    monkeypatch.setattr(plaid_account_sync_manager, "sync_plaid_accounts",
                        MagicMock(side_effect=RuntimeError(marker)))
    monkeypatch.setattr(plaid_access, "create_link_token",
                        MagicMock(side_effect=plaid_access.PlaidAccessError(400, marker)))
    for path, body, status in (("sync_accounts", {}, 500), ("create_link_token", {}, 400),
                               ("exchange_public_token", {"public_token": [marker]}, 422)):
        res = client.post("/api/plaid/" + path, json=body, headers={"Origin": "http://testserver"})
        assert res.status_code == status
        assert marker not in res.text
    assert marker not in capsys.readouterr().err + caplog.text


@pytest.mark.parametrize("cli", ["migrate", "healthcheck"])
def test_cli_invalid_env_does_not_fail_at_import(cli):
    import subprocess
    import sys
    result = subprocess.run(
        [sys.executable, "-m", "backend.hosts." + cli],
        env={"PYTHON_DOTENV_DISABLED": "1", "POSTGRES_PORT": "PRIVATE_PORT",
             "PLAID_ENVIRONMENT": "invalid"},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 1
    assert "configuration" in result.stderr.lower()
    assert "PRIVATE_PORT" not in result.stderr
    assert "Traceback" not in result.stderr


def test_migration_and_seed_failures_stop_provisioning(monkeypatch, capsys):
    access, _, migrate = _load_deployment_modules()
    engine = MagicMock()
    monkeypatch.setattr(access, "create_db_engine", lambda **kw: engine)
    grant = MagicMock()
    monkeypatch.setattr(access, "ensure_app_role_and_grants", grant)
    stages = ["migrate_review_state", "migrate_reconciliation_state", "migrate_merchant_state",
              "migrate_categorization_rules", "migrate_ml_state", "migrate_recurring_state",
              "migrate_split_state", "migrate_budget_category_integrity",
              "migrate_transaction_description_integrity", "migrate_plaid_token_encryption", "init_db"]
    for step in ["create_all", *stages]:
        calls = []

        def stage(name):
            def run(*args, **kwargs):
                calls.append(name)
                if name == step:
                    raise RuntimeError("SQL PRIVATE")
                return False
            return run

        monkeypatch.setattr(access.models.Base.metadata, "create_all", stage("create_all"))
        for name in stages:
            monkeypatch.setattr(access, name, stage(name))
        assert migrate.run_migrate(_valid_migrate_env()) == 1
        assert calls[-1] == step
        assert "PRIVATE" not in capsys.readouterr().err
        grant.assert_not_called()


def test_plaid_settings_reject_unusable_keys_and_sdk_environment():
    for overrides in ({"PLAID_TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode() + "!"},
                      {"PLAID_CLIENT_ID": "test", "PLAID_SECRET": "secret"},
                      {"PLAID_ENVIRONMENT": "Development"}):
        with pytest.raises(ValidationError):
            AppSettings.from_env(_valid_app_env(**overrides))


@pytest.mark.parametrize("status", [200, 302, 401, 403, 500])
def test_protected_probe_uses_public_host_with_no_proxy_or_redirect(monkeypatch, status):
    access, _, _ = _load_deployment_modules()
    requests_seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests_seen.append((self.path, self.headers["Host"], self.headers.get("Tailscale-User-Login")))
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/other")
            self.end_headers()

        def log_message(self, format, *args):
            pass

    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    server, port = _start_test_server(Handler)
    try:
        ok, _ = access.probe_loopback_status(f"http://127.0.0.1:{port}/api/accounts/",
                                              expected_status=403, host="uat.test:8443")
        assert ok is (status == 403)
        assert requests_seen == [("/api/accounts/", "uat.test:8443", None)]
    finally:
        server.shutdown()
        server.server_close()


def test_healthcheck_rejects_admin_after_successful_http(monkeypatch, capsys):
    access, healthcheck, _ = _load_deployment_modules()
    engine = MagicMock()
    monkeypatch.setattr(access, "probe_loopback_http", lambda url: (True, "ok"))
    monkeypatch.setattr(access, "create_db_engine", lambda **kw: engine)
    monkeypatch.setattr(access, "verify_app_role_least_privilege",
                        lambda *a, **kw: access.RoleVerificationResult(False, ("PRIVATE",)))
    monkeypatch.setattr(access, "check_database_readiness",
                        lambda e: access.DatabaseReadiness(True, "test", (), ()))
    assert healthcheck.run_healthcheck(_valid_app_env()) == 1
    assert "PRIVATE" not in capsys.readouterr().err
    engine.dispose.assert_called_once()


def test_production_startup_does_not_log_configuration_or_traceback():
    import subprocess
    import sys
    result = subprocess.run(
        [sys.executable, "-c", "from backend.hosts.production import create_app; create_app()"],
        env=_valid_app_env(PLAID_CLIENT_ID="PRIVATE"), capture_output=True, text=True, timeout=15,
    )
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert "PRIVATE" not in result.stderr


def test_invalid_runtime_directories_are_rejected(tmp_path):
    for path in ("/", "../models", "/inside/../models", "/tmp/\x00models"):
        with pytest.raises(ValidationError):
            AppSettings.from_env(_valid_app_env(MODEL_DIR=path))
    settings = AppSettings.from_env(_valid_app_env(MODEL_DIR=str(tmp_path / "models")))
    with pytest.raises(ValueError):
        create_app(settings, static_dir=tmp_path)


def test_direct_settings_validation_redacts_model_and_field_inputs():
    values = {name.lower(): value for name, value in _valid_app_env(
        AUTH_MODE="tailscale_header", POSTGRES_PASSWORD="PRIVATE",
    ).items()}
    for extra in ({}, {"plaid_token_encryption_key": "PRIVATE"}):
        with pytest.raises(ValidationError) as caught:
            AppSettings.model_validate({**values, **extra})
        assert "PRIVATE" not in caught.value.json()
        assert "PRIVATE" not in repr(caught.value.errors())
