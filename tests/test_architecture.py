"""
Architecture boundary tests enforcing repository Volatility-Based Decomposition (VBD)
dependency rules using AST inspection (no database connection required).

Covers the actual repository layout:
- backend/domain/   (Engines / pure domain helpers: strictly infrastructure-free)
- backend/managers/ (Workflow orchestrators: no FastAPI/HTTP/host/router/SDK imports)
- backend/hosts/    (Production composition roots: no direct DB/driver/HTTP client/SQL)
- backend/access/   (ResourceAccess: owns SQL, drivers, migrations, SDKs, network/disk I/O)
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"


def _iter_python_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*.py") if p.is_file())


def _extract_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                prefix = "." * node.level
                if node.module:
                    imports.add(f"{prefix}{node.module}")
                for alias in node.names:
                    target = f"{prefix}{node.module}.{alias.name}" if node.module else f"{prefix}{alias.name}"
                    imports.add(target)
            elif node.module:
                imports.add(node.module)
                imports.update(f'{node.module}.{alias.name}' for alias in node.names)
    return imports


def _extract_call_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name):
                    names.add(f"{node.func.value.id}.{node.func.attr}")
                names.add(f".{node.func.attr}")
    return names


def _matches_prefix(imports: set[str], prefixes: tuple[str, ...]) -> list[str]:
    hits = []
    for imp in sorted(imports):
        for prefix in prefixes:
            if imp == prefix or imp.startswith(f"{prefix}.") or imp.startswith(prefix) and prefix.endswith("."):
                hits.append(imp)
                break
    return hits


def test_domain_is_infrastructure_free():
    forbidden_imports = (
        "fastapi",
        "pydantic",
        "sqlalchemy",
        "psycopg2",
        "psycopg",
        "sqlite3",
        "alembic",
        "requests",
        "httpx",
        "urllib",
        "plaid",
        "dotenv",
        "joblib",
        "os",
        "pathlib",
        "backend.access",
        "backend.managers",
        "backend.routers",
        "backend.hosts",
        "backend.models",
        "backend.schemas",
        "backend.database",
        "..access",
        "..managers",
        "..routers",
        "..hosts",
        "..models",
        "..schemas",
        "..database",
    )
    forbidden_calls = {"open", "os.getenv", "os.environ.get", "getenv"}

    violations: list[str] = []
    for path in _iter_python_files(BACKEND_DIR / "domain"):
        bad_imports = _matches_prefix(_extract_imports(path), forbidden_imports)
        if bad_imports:
            violations.append(f"{path.relative_to(REPO_ROOT)} imports {bad_imports}")
        bad_calls = sorted(forbidden_calls & _extract_call_names(path))
        if bad_calls:
            violations.append(f"{path.relative_to(REPO_ROOT)} calls {bad_calls}")

    assert not violations, "Domain layer boundary violations:\n" + "\n".join(violations)


def test_managers_have_no_transport_or_raw_sdk_imports():
    forbidden_imports = (
        "fastapi",
        "uvicorn",
        "starlette",
        "requests",
        "httpx",
        "urllib",
        "plaid",
        "psycopg2",
        "psycopg",
        "sqlite3",
        "alembic",
        "backend.routers",
        "backend.hosts",
        "..routers",
        "..hosts",
    )
    forbidden_calls = {"open", "os.getenv", "getenv"}

    violations: list[str] = []
    for path in _iter_python_files(BACKEND_DIR / "managers"):
        bad_imports = _matches_prefix(_extract_imports(path), forbidden_imports)
        if bad_imports:
            violations.append(f"{path.relative_to(REPO_ROOT)} imports {bad_imports}")
        bad_calls = sorted(forbidden_calls & _extract_call_names(path))
        if bad_calls:
            violations.append(f"{path.relative_to(REPO_ROOT)} calls {bad_calls}")

    assert not violations, "Manager layer boundary violations:\n" + "\n".join(violations)


def test_hosts_contain_no_direct_db_drivers_sql_or_http_clients():
    forbidden_imports = (
        "sqlalchemy",
        "psycopg2",
        "psycopg",
        "sqlite3",
        "alembic",
        "requests",
        "httpx",
        "urllib.request",
        "plaid",
        "joblib",
        "backend.database",
        "backend.models",
        "backend.initial_data",
        "..database",
        "..models",
        "..initial_data",
    )
    forbidden_calls = {"open", "text", ".execute", ".raw_connection"}

    violations: list[str] = []
    for path in _iter_python_files(BACKEND_DIR / "hosts"):
        bad_imports = _matches_prefix(_extract_imports(path), forbidden_imports)
        if bad_imports:
            violations.append(f"{path.relative_to(REPO_ROOT)} imports {bad_imports}")
        bad_calls = sorted(forbidden_calls & _extract_call_names(path))
        if bad_calls:
            violations.append(f"{path.relative_to(REPO_ROOT)} calls {bad_calls}")

    assert not violations, "Host layer boundary violations:\n" + "\n".join(violations)


def test_boundary_scan_includes_packages_and_absolute_from_imports(tmp_path):
    package = tmp_path / "sub"
    package.mkdir()
    module = package / "__init__.py"
    module.write_text("from backend import database\nfrom urllib import request\n")
    assert module in _iter_python_files(tmp_path)
    assert {"backend.database", "urllib.request"} <= _extract_imports(module)


def test_dev_commands_target_legacy_compose(tmp_path, monkeypatch):
    import os
    import subprocess

    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\necho "$COMPOSE_FILE $*"\n')
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    result = subprocess.run(["bash", "manage.sh", "start", "dev"], check=True,
                            capture_output=True, text=True)
    assert "docker-compose.yml" in result.stdout
