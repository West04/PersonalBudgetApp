"""
Typed Pydantic startup configuration models validated strictly at the host boundary.

Rules enforced:
- Hostnames must be valid host literals (no schemes, paths, whitespace, or ports).
- URLs (when configured) must be http(s) origins with no trailing slash.
- Ports must be in 1..65535.
- Required secrets must be non-empty SecretStr values and are never echoed in errors.
- Admin and app database roles in migration config must be distinct.
- Plaid client credentials must be configured as a pair or both left empty.
- PLAID_TOKEN_ENCRYPTION_KEY, when non-empty, must be a valid 32-byte urlsafe-base64 Fernet key.
- Auth mode ("none" or "tailscale_header") is mutually exclusive with allowlist config:
  "tailscale_header" requires a non-empty TAILSCALE_ALLOWED_LOGINS allowlist;
  "none" rejects a non-empty TAILSCALE_ALLOWED_LOGINS value.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
from typing import Literal, Mapping
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_PG_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9._%+@-]+$")

PlaidEnvironment = Literal["Sandbox", "Development", "Production"]
AuthMode = Literal["none", "tailscale_header"]


def _parse_allowed_logins(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    seen: dict[str, None] = {}
    for item in raw.split(","):
        cleaned = item.strip().lower()
        if not cleaned:
            continue
        if not _LOGIN_RE.match(cleaned):
            raise ValueError("TAILSCALE_ALLOWED_LOGINS contains an invalid login entry")
        seen[cleaned] = None
    return tuple(seen.keys())


def _validate_hostname(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _HOSTNAME_RE.match(cleaned) or ".." in cleaned:
        raise ValueError("must be a valid hostname without scheme, port, path, or whitespace")
    return cleaned


def _validate_pg_identifier(value: str) -> str:
    cleaned = value.strip()
    if not _PG_IDENT_RE.match(cleaned):
        raise ValueError("must be a valid PostgreSQL identifier")
    return cleaned


def _validate_origin_url(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith("/"):
        raise ValueError("must not have a trailing slash")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("must be a valid http or https URL")
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("must be an origin URL without path, query, or fragment")
    return cleaned


def _validate_secret_non_empty(value: SecretStr) -> SecretStr:
    if not value.get_secret_value().strip():
        raise ValueError("must not be empty")
    return value


def _validate_optional_fernet_key(value: SecretStr | None) -> SecretStr | None:
    if value is None:
        return None
    raw = value.get_secret_value().strip()
    if not raw:
        return None
    try:
        decoded = base64.urlsafe_b64decode(raw.encode("utf-8"))
    except (ValueError, binascii.Error):
        raise ValueError("must be a valid 32-byte urlsafe-base64 Fernet key") from None
    if len(decoded) != 32:
        raise ValueError("must be a valid 32-byte urlsafe-base64 Fernet key")
    return SecretStr(raw)


def _opt_str(env: Mapping[str, str], key: str) -> str | None:
    val = env.get(key)
    if val is None:
        return None
    stripped = val.strip()
    return stripped if stripped else None


def _opt_secret(env: Mapping[str, str], key: str) -> SecretStr | None:
    val = _opt_str(env, key)
    return SecretStr(val) if val is not None else None


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"invalid boolean value: {value!r}")


class AppSettings(BaseModel):
    """Startup configuration for the production FastAPI host."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    postgres_host: str
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_database: str
    postgres_user: str
    postgres_password: SecretStr

    app_port: int = Field(default=8000, ge=1, le=65535)
    static_dir: str = "/app/static"
    model_dir: str = "/app/data/models"
    public_origin: str | None = None
    enable_api_docs: bool = False
    auth_mode: AuthMode = "none"
    tailscale_allowed_logins: tuple[str, ...] = ()

    plaid_environment: PlaidEnvironment = "Sandbox"
    plaid_client_id: str | None = None
    plaid_secret: SecretStr | None = None
    plaid_token_encryption_key: SecretStr | None = None

    @field_validator("postgres_host")
    @classmethod
    def check_host(cls, v: str) -> str:
        return _validate_hostname(v)

    @field_validator("postgres_database", "postgres_user")
    @classmethod
    def check_pg_ident(cls, v: str) -> str:
        return _validate_pg_identifier(v)

    @field_validator("postgres_password")
    @classmethod
    def check_pg_password(cls, v: SecretStr) -> SecretStr:
        return _validate_secret_non_empty(v)

    @field_validator("public_origin")
    @classmethod
    def check_public_origin(cls, v: str | None) -> str | None:
        return _validate_origin_url(v)

    @field_validator("static_dir", "model_dir")
    @classmethod
    def check_non_empty_path(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("must not be empty")
        return cleaned

    @field_validator("tailscale_allowed_logins", mode="before")
    @classmethod
    def check_allowed_logins(cls, v: object) -> tuple[str, ...]:
        if isinstance(v, str) or v is None:
            return _parse_allowed_logins(v)
        if isinstance(v, (list, tuple)):
            return _parse_allowed_logins(",".join(str(item) for item in v))
        raise ValueError("TAILSCALE_ALLOWED_LOGINS must be a comma-separated string or sequence")

    @field_validator("plaid_token_encryption_key")
    @classmethod
    def check_fernet_key(cls, v: SecretStr | None) -> SecretStr | None:
        return _validate_optional_fernet_key(v)

    @model_validator(mode="after")
    def check_plaid_pair(self) -> AppSettings:
        has_client_id = bool(self.plaid_client_id)
        has_secret = self.plaid_secret is not None and bool(self.plaid_secret.get_secret_value())
        if has_client_id != has_secret:
            raise ValueError("PLAID_CLIENT_ID and PLAID_SECRET must both be set or both be empty")
        return self

    @model_validator(mode="after")
    def check_auth_mode(self) -> AppSettings:
        if self.auth_mode == "tailscale_header" and not self.tailscale_allowed_logins:
            raise ValueError(
                "TAILSCALE_ALLOWED_LOGINS must be set when AUTH_MODE=tailscale_header"
            )
        if self.auth_mode == "none" and self.tailscale_allowed_logins:
            raise ValueError(
                "TAILSCALE_ALLOWED_LOGINS must be empty when AUTH_MODE=none"
            )
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AppSettings:
        source = os.environ if env is None else env
        if source.get("POSTGRES_ADMIN_PASSWORD"):
            raise ValueError("POSTGRES_ADMIN_PASSWORD must not be supplied to the app runtime")
        return cls(
            postgres_host=source.get("POSTGRES_HOST", ""),
            postgres_port=int(source.get("POSTGRES_PORT", "5432")),
            postgres_database=source.get("POSTGRES_DATABASE", ""),
            postgres_user=source.get("POSTGRES_USER", ""),
            postgres_password=SecretStr(source.get("POSTGRES_PASSWORD", "")),
            app_port=int(source.get("APP_PORT", "8000")),
            static_dir=_opt_str(source, "STATIC_DIR") or "/app/static",
            model_dir=_opt_str(source, "MODEL_DIR") or "/app/data/models",
            public_origin=_opt_str(source, "PUBLIC_ORIGIN"),
            enable_api_docs=_parse_bool(source.get("ENABLE_API_DOCS"), default=False),
            auth_mode=_opt_str(source, "AUTH_MODE") or "none",  # type: ignore[arg-type]
            tailscale_allowed_logins=source.get("TAILSCALE_ALLOWED_LOGINS", ""),  # type: ignore[arg-type]
            plaid_environment=_opt_str(source, "PLAID_ENVIRONMENT") or "Sandbox",  # type: ignore[arg-type]
            plaid_client_id=_opt_str(source, "PLAID_CLIENT_ID"),
            plaid_secret=_opt_secret(source, "PLAID_SECRET"),
            plaid_token_encryption_key=_opt_secret(source, "PLAID_TOKEN_ENCRYPTION_KEY"),
        )


class MigrateSettings(BaseModel):
    """Startup configuration for the one-shot database migration & role CLI."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    postgres_host: str
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_database: str
    postgres_admin_user: str
    postgres_admin_password: SecretStr
    postgres_app_user: str
    postgres_app_password: SecretStr
    plaid_token_encryption_key: SecretStr | None = None

    @field_validator("postgres_host")
    @classmethod
    def check_host(cls, v: str) -> str:
        return _validate_hostname(v)

    @field_validator("postgres_database", "postgres_admin_user", "postgres_app_user")
    @classmethod
    def check_pg_ident(cls, v: str) -> str:
        return _validate_pg_identifier(v)

    @field_validator("postgres_admin_password", "postgres_app_password")
    @classmethod
    def check_passwords(cls, v: SecretStr) -> SecretStr:
        return _validate_secret_non_empty(v)

    @field_validator("plaid_token_encryption_key")
    @classmethod
    def check_fernet_key(cls, v: SecretStr | None) -> SecretStr | None:
        return _validate_optional_fernet_key(v)

    @model_validator(mode="after")
    def check_distinct_roles(self) -> MigrateSettings:
        if self.postgres_app_user == self.postgres_admin_user:
            raise ValueError(
                "POSTGRES_APP_USER must differ from POSTGRES_ADMIN_USER for least-privilege separation"
            )
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MigrateSettings:
        source = os.environ if env is None else env
        return cls(
            postgres_host=source.get("POSTGRES_HOST", ""),
            postgres_port=int(source.get("POSTGRES_PORT", "5432")),
            postgres_database=source.get("POSTGRES_DATABASE", ""),
            postgres_admin_user=source.get("POSTGRES_ADMIN_USER", ""),
            postgres_admin_password=SecretStr(source.get("POSTGRES_ADMIN_PASSWORD", "")),
            postgres_app_user=source.get("POSTGRES_APP_USER", ""),
            postgres_app_password=SecretStr(source.get("POSTGRES_APP_PASSWORD", "")),
            plaid_token_encryption_key=_opt_secret(source, "PLAID_TOKEN_ENCRYPTION_KEY"),
        )


class HealthcheckSettings(BaseModel):
    """Startup configuration for the in-container healthcheck CLI."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    postgres_host: str
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_database: str
    postgres_user: str
    postgres_password: SecretStr
    app_port: int = Field(default=8000, ge=1, le=65535)
    auth_mode: AuthMode = "none"

    @field_validator("postgres_host")
    @classmethod
    def check_host(cls, v: str) -> str:
        return _validate_hostname(v)

    @field_validator("postgres_database", "postgres_user")
    @classmethod
    def check_pg_ident(cls, v: str) -> str:
        return _validate_pg_identifier(v)

    @field_validator("postgres_password")
    @classmethod
    def check_password(cls, v: SecretStr) -> SecretStr:
        return _validate_secret_non_empty(v)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> HealthcheckSettings:
        source = os.environ if env is None else env
        return cls(
            postgres_host=source.get("POSTGRES_HOST", ""),
            postgres_port=int(source.get("POSTGRES_PORT", "5432")),
            postgres_database=source.get("POSTGRES_DATABASE", ""),
            postgres_user=source.get("POSTGRES_USER", ""),
            postgres_password=SecretStr(source.get("POSTGRES_PASSWORD", "")),
            app_port=int(source.get("APP_PORT", "8000")),
            auth_mode=_opt_str(source, "AUTH_MODE") or "none",  # type: ignore[arg-type]
        )
