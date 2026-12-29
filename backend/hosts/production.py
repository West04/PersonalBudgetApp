"""
Production ASGI composition root.

Serves:
- /api/health  (lightweight liveness probe; DB/schema checked by backend.hosts.healthcheck)
- /api/...     (all existing FastAPI routers, prefixed under /api so they never
                collide with Nuxt page routes such as /accounts, /categories,
                /transactions, /credit-cards, or /upload)
- /*           (built Nuxt static SPA assets from STATIC_DIR with safe path
                resolution and SPA fallback to 200.html / index.html)

No schema migrations, no seed writes, and no Node runtime run here.
Run with:
    uvicorn backend.hosts.production:create_app --factory --host 0.0.0.0 --port 8000 \
        --no-proxy-headers --no-access-log
"""

from __future__ import annotations

import hmac
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .config import AppSettings


def _resolve_static_file(static_root: Path, request_path: str) -> Path | None:
    """
    Resolve a request path to a concrete file inside static_root, blocking any
    path traversal outside static_root. Falls back to <dir>/index.html for
    prerendered directory routes, then 200.html / index.html for SPA routes.
    """
    relative = request_path.lstrip("/")
    if not relative:
        for entry in ("index.html", "200.html"):
            candidate = (static_root / entry).resolve()
            if candidate.is_relative_to(static_root) and candidate.is_file():
                return candidate
        return None

    candidate = (static_root / relative).resolve()
    if not candidate.is_relative_to(static_root):
        return None

    if candidate.is_file():
        return candidate

    nested_index = (candidate / "index.html").resolve()
    if nested_index.is_relative_to(static_root) and nested_index.is_file():
        return nested_index

    for fallback in ("200.html", "index.html"):
        fallback_path = (static_root / fallback).resolve()
        if fallback_path.is_relative_to(static_root) and fallback_path.is_file():
            return fallback_path

    return None


def _mount_static_spa(app: FastAPI, static_dir: Path) -> None:
    """Mount static file & SPA fallback handler strictly after all /api routes."""
    static_root = static_dir.resolve()

    @app.api_route(
        "/{full_path:path}",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )
    async def serve_spa(request: Request, full_path: str) -> Response:
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not found"})
        if request.method not in {"GET", "HEAD"}:
            return JSONResponse(status_code=405, content={"detail": "Method not allowed"})
        if not static_root.is_dir():
            return JSONResponse(status_code=404, content={"detail": "Static assets not available"})
        resolved = _resolve_static_file(static_root, full_path)
        if resolved is None:
            return JSONResponse(status_code=404, content={"detail": "Not found"})
        return FileResponse(resolved)


def _register_api_routers(app: FastAPI) -> None:
    """Import and mount all existing API routers under /api."""
    from ..routers import (
        accounts,
        budgets,
        categories,
        credit_cards,
        ml,
        plaid,
        recurring,
        rules,
        summaries,
        transactions,
        upload,
    )

    api_router = APIRouter(prefix="/api")

    @api_router.get("/health", tags=["Health"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    for router_module in (
        categories,
        budgets,
        transactions,
        plaid,
        summaries,
        accounts,
        upload,
        credit_cards,
        rules,
        ml,
        recurring,
    ):
        api_router.include_router(router_module.router)

    app.include_router(api_router)


def create_app(
    settings: AppSettings | None = None,
    *,
    static_dir: Path | None = None,
    router_registrar: Callable[[FastAPI], None] | None = None,
) -> FastAPI:
    """
    Production FastAPI application factory wired via constructor injection.
    Validates startup environment settings before constructing the app.
    """
    resolved_settings = settings if settings is not None else AppSettings.from_env()
    resolved_static_dir = static_dir if static_dir is not None else Path(resolved_settings.static_dir)

    docs_url = "/api/docs" if resolved_settings.enable_api_docs else None
    redoc_url = "/api/redoc" if resolved_settings.enable_api_docs else None
    openapi_url = "/api/openapi.json" if resolved_settings.enable_api_docs else None

    app = FastAPI(
        title="Budget App",
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
    )
    app.state.settings = resolved_settings

    # Inner middleware: enforce Tailscale-User-Login allowlist when enabled.
    # Exempts only GET/HEAD /api/health so loopback healthchecks work without identity headers.
    # Must be registered before security headers middleware (Starlette runs middleware LIFO)
    # so 403 responses also carry security headers.
    if resolved_settings.auth_mode == "tailscale_header":
        allowed_logins = resolved_settings.tailscale_allowed_logins

        @app.middleware("http")
        async def enforce_tailscale_login(request: Request, call_next):
            if request.url.path == "/api/health" and request.method in {"GET", "HEAD"}:
                return await call_next(request)
            header_values = request.headers.getlist("tailscale-user-login")
            if len(header_values) != 1:
                return JSONResponse(status_code=403, content={"detail": "Forbidden"})
            presented = header_values[0].strip().lower()
            if not presented or not any(
                hmac.compare_digest(presented, allowed) for allowed in allowed_logins
            ):
                return JSONResponse(status_code=403, content={"detail": "Forbidden"})
            return await call_next(request)

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    if router_registrar is not None:
        router_registrar(app)
    else:
        _register_api_routers(app)

    _mount_static_spa(app, resolved_static_dir)
    return app
