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

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import FileResponse, JSONResponse, Response

from .config import AppSettings


def _resolve_static_file(static_root: Path, request_path: str) -> Path | None:
    """
    Resolve a request path to a concrete file inside static_root, blocking any
    path traversal outside static_root. Falls back to <dir>/index.html for
    prerendered directory routes, then 200.html / index.html for SPA routes.
    """
    if "\x00" in request_path or "\\" in request_path or ".." in request_path.split("/"):
        return None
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

    # Only unmatched routes reach the SPA. A catch-all route masks real 405s
    # and only covers a finite list of HTTP verbs.
    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> Response:
        path = request.scope["path"]
        if exc.status_code >= 500:
            return JSONResponse({"detail": "Internal server error"}, status_code=exc.status_code)
        if path.startswith("/api/plaid/") and "endpoint" in request.scope:
            return JSONResponse({"detail": "Plaid request failed"}, status_code=exc.status_code)
        if exc.status_code != 404 or "endpoint" in request.scope:
            return await http_exception_handler(request, exc)
        missing = JSONResponse({"detail": "Not found"}, status_code=404)
        if path == "/api" or path.startswith(("/api/", "//")):
            return missing
        if request.method not in {"GET", "HEAD"}:
            return JSONResponse(status_code=405, content={"detail": "Method not allowed"})
        try:
            resolved = _resolve_static_file(static_root, path)
        except (OSError, RuntimeError, ValueError):
            return missing
        return FileResponse(resolved) if resolved else missing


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

    @api_router.api_route("/health", methods=["GET", "HEAD"], tags=["Health"])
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
    try:
        resolved_settings = settings if settings is not None else AppSettings.from_env()
        resolved_static_dir = static_dir if static_dir is not None else Path(resolved_settings.static_dir)
        model_root = Path(resolved_settings.model_dir).resolve()
        static_root = resolved_static_dir.resolve()
        if model_root.is_relative_to(static_root) or static_root.is_relative_to(model_root):
            raise ValueError("Static and model directories must be separate")
    except (ValueError, OSError, RuntimeError):
        if settings is not None:
            raise
        raise SystemExit("Invalid production configuration.") from None

    docs_url = "/api/docs" if resolved_settings.enable_api_docs else None
    redoc_url = "/api/redoc" if resolved_settings.enable_api_docs else None
    openapi_url = "/api/openapi.json" if resolved_settings.enable_api_docs else None

    origin = resolved_settings.public_origin
    authority = origin.split("://", 1)[1]

    async def check_origin(request: Request) -> None:
        # Serve supplies identity even on cross-site browser submissions.
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.headers.getlist("origin") != [origin]:
                raise HTTPException(403, "Forbidden")

    app = FastAPI(
        dependencies=[Depends(check_origin)],
        redirect_slashes=False,
        title="Budget App",
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
    )
    app.state.settings = resolved_settings

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
        # Validation errors can contain the whole request body, including tokens.
        return JSONResponse({"detail": "Invalid request"}, status_code=422)

    def allowed(request: Request) -> bool:
        scope = request.scope
        health = (
            request.method in {"GET", "HEAD"}
            and scope["path"] == "/api/health"
            and scope.get("raw_path") == b"/api/health"
        )
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or not hosts[0].isascii():
            return False
        if hosts[0].lower() != authority:
            return health and hosts[0] == f"127.0.0.1:{resolved_settings.app_port}"
        if health or resolved_settings.auth_mode == "none":
            return True
        values = request.headers.getlist("tailscale-user-login")
        if len(values) != 1 or not values[0].isascii():
            return False
        presented = values[0].strip(" \t").lower()
        return any(hmac.compare_digest(presented, login)
                   for login in resolved_settings.tailscale_allowed_logins)

    @app.middleware("http")
    async def protect_request(request: Request, call_next):
        try:
            if allowed(request):
                response = await call_next(request)
            else:
                response = JSONResponse({"detail": "Forbidden"}, status_code=403)
        except Exception:
            # Do not re-raise into Uvicorn's traceback logger.
            response = JSONResponse({"detail": "Internal server error"}, status_code=500)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    if router_registrar is not None:
        router_registrar(app)
    else:
        _register_api_routers(app)

    _mount_static_spa(app, resolved_static_dir)
    return app
