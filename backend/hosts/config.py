"""
Typed Pydantic startup configuration models validated strictly at the host boundary.

Rules enforced:
- Hostnames must be valid host literals (no schemes, paths, whitespace, or ports).
- Public URLs must be http(s) origins with no trailing slash.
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
from typing import Any, Literal, Mapping, Self

from pydantic import (
    BaseModel, ConfigDict, Field, ModelWrapValidatorHandler, SecretStr, ValidationError,
    field_validator, model_validator,
)

_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_PG_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_LOCAL_RE = re.compile(r"[a-z0-9_%+-]+(?:\.[a-z0-9_%+-]+)*")

PlaidEnvironment = Literal["Sandbox", "Production"]
AuthMode = Literal["none", "tailscale_header"]


def _parse_allowed_logins(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    if not raw.isascii() or "\r" in raw or "\n" in raw:
        raise ValueError("Invalid characters in TAILSCALE_ALLOWED_LOGINS")
    seen: dict[str, None] = {}
    for item in raw.split(","):
        cleaned = item.strip().lower()
        local, _, domain = cleaned.partition("@")
        if not _LOCAL_RE.fullmatch(local) or len(local) > 64 or "." not in domain or len(cleaned) > 254:
            raise ValueError("TAILSCALE_ALLOWED_LOGINS contains an invalid login entry")
        _validate_hostname(domain)
        seen[cleaned] = None
    return tuple(seen.keys())


def _validate_hostname(value: str) -> str:
    if len(value) > 253 or not all(_LABEL_RE.fullmatch(label) for label in value.split(".")):
        raise ValueError("must be a valid hostname without scheme, port, path, or whitespace")
    return value


def _validate_pg_identifier(value: str) -> str:
    if not _PG_IDENT_RE.fullmatch(value):
        raise ValueError("must be a valid PostgreSQL identifier")
    return value


def _validate_origin_url(value: str) -> str:
    match = re.fullmatch(r"(https?)://([a-zA-Z0-9.-]+)(?::([0-9]{1,5}))?", value, re.ASCII | re.I)
    if not match:
        raise ValueError("must be an HTTP(S) origin without credentials, path, query or fragment")
    scheme, hostname, port = match.groups()
    origin = f"{scheme.lower()}://{_validate_hostname(hostname).lower()}"
    if port:
        number = int(port)
        if not 1 <= number <= 65535:
            raise ValueError("invalid origin port")
        if number != (443 if scheme.lower() == "https" else 80):
            origin += f":{number}"
    return origin


def _port(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", value):
        raise ValueError("invalid port")
    return int(value)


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
    if len(decoded) != 32 or base64.urlsafe_b64encode(decoded).decode() != raw:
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
    raise ValueError("invalid boolean value")


class _Settings(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    @model_validator(mode="wrap")
    @classmethod
    def redact_errors(cls, values: Any, handler: ModelWrapValidatorHandler[Self]) -> Self:
        # hide_input_in_errors covers str(exc), but errors() and json() otherwise
        # still contain the entire input mapping for cross-field failures.
        try:
            return handler(values)
        except ValidationError as exc:
            raise ValidationError.from_exception_data(
                cls.__name__, [
                    {"type": "value_error", "loc": e["loc"], "input": None,
                     "ctx": {"error": ValueError(e["msg"].removeprefix("Value error, "))}}
                    for e in exc.errors(include_input=False)
                ], hide_input=True,
            ) from None

    @classmethod
    def _from_values(cls, **values: object) -> Self:
        return cls.model_validate(values)


class AppSettings(_Settings):
    """Startup configuration for the production FastAPI host."""

    postgres_host: str
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_database: str
    postgres_user: str
    postgres_password: SecretStr

    app_port: int = Field(default=8000, ge=1, le=65535)
    static_dir: str = "/app/static"
    model_dir: str = "/app/data/models"
    public_origin: str
    enable_api_docs: bool = False
    auth_mode: AuthMode
    tailscale_allowed_logins: tuple[str, ...] = ()

    plaid_environment: PlaidEnvironment = "Sandbox"
    plaid_client_id: str | None = Field(default=None, repr=False)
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
    def check_public_origin(cls, v: str) -> str:
        return _validate_origin_url(v)

    @field_validator("static_dir", "model_dir")
    @classmethod
    def check_non_empty_path(cls, v: str) -> str:
        if not v.startswith("/") or v == "/" or ".." in v.split("/") or "\x00" in v:
            raise ValueError("must be an absolute directory path without parent traversal")
        return v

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

    # Cross-field validation must run inside the redaction wrapper.
    def model_post_init(self, context: Any) -> None:
        has_client_id = bool(self.plaid_client_id)
        has_secret = self.plaid_secret is not None and bool(self.plaid_secret.get_secret_value())
        if has_client_id != has_secret:
            raise ValueError("PLAID_CLIENT_ID and PLAID_SECRET must both be set or both be empty")
        if has_client_id and self.plaid_token_encryption_key is None:
            raise ValueError("Plaid credentials require PLAID_TOKEN_ENCRYPTION_KEY")
        if self.auth_mode == "tailscale_header" and not self.tailscale_allowed_logins:
            raise ValueError(
                "TAILSCALE_ALLOWED_LOGINS must be set when AUTH_MODE=tailscale_header"
            )
        if self.auth_mode == "none" and self.tailscale_allowed_logins:
            raise ValueError(
                "TAILSCALE_ALLOWED_LOGINS must be empty when AUTH_MODE=none"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AppSettings:
        source = os.environ if env is None else env
        if "POSTGRES_ADMIN_USER" in source or "POSTGRES_ADMIN_PASSWORD" in source:
            raise ValueError("POSTGRES_ADMIN_USER and POSTGRES_ADMIN_PASSWORD must not be supplied to the app runtime")
        return cls._from_values(
            postgres_host=source.get("POSTGRES_HOST", ""),
            postgres_port=_port(source.get("POSTGRES_PORT", "5432")),
            postgres_database=source.get("POSTGRES_DATABASE", ""),
            postgres_user=source.get("POSTGRES_USER", ""),
            postgres_password=SecretStr(source.get("POSTGRES_PASSWORD", "")),
            app_port=_port(source.get("APP_PORT", "8000")),
            static_dir=_opt_str(source, "STATIC_DIR") or "/app/static",
            model_dir=_opt_str(source, "MODEL_DIR") or "/app/data/models",
            public_origin=source.get("PUBLIC_ORIGIN", ""),
            enable_api_docs=_parse_bool(source.get("ENABLE_API_DOCS"), default=False),
            auth_mode=source.get("AUTH_MODE", ""),
            tailscale_allowed_logins=source.get("TAILSCALE_ALLOWED_LOGINS", ""),
            plaid_environment=source.get("PLAID_ENVIRONMENT", "Sandbox"),
            plaid_client_id=_opt_str(source, "PLAID_CLIENT_ID"),
            plaid_secret=_opt_secret(source, "PLAID_SECRET"),
            plaid_token_encryption_key=_opt_secret(source, "PLAID_TOKEN_ENCRYPTION_KEY"),
        )


class MigrateSettings(_Settings):
    """Startup configuration for the one-shot database migration & role CLI."""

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

    def model_post_init(self, context: Any) -> None:
        if self.postgres_admin_password == self.postgres_app_password:
            raise ValueError("Admin and application passwords must differ")
        if self.postgres_app_user == self.postgres_admin_user:
            raise ValueError(
                "POSTGRES_APP_USER must differ from POSTGRES_ADMIN_USER for least-privilege separation"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MigrateSettings:
        source = os.environ if env is None else env
        return cls._from_values(
            postgres_host=source.get("POSTGRES_HOST", ""),
            postgres_port=_port(source.get("POSTGRES_PORT", "5432")),
            postgres_database=source.get("POSTGRES_DATABASE", ""),
            postgres_admin_user=source.get("POSTGRES_ADMIN_USER", ""),
            postgres_admin_password=SecretStr(source.get("POSTGRES_ADMIN_PASSWORD", "")),
            postgres_app_user=source.get("POSTGRES_APP_USER", ""),
            postgres_app_password=SecretStr(source.get("POSTGRES_APP_PASSWORD", "")),
            plaid_token_encryption_key=_opt_secret(source, "PLAID_TOKEN_ENCRYPTION_KEY"),
        )


class HealthcheckSettings(_Settings):
    """Startup configuration for the in-container healthcheck CLI."""

    postgres_host: str
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_database: str
    postgres_user: str
    postgres_password: SecretStr
    app_port: int = Field(default=8000, ge=1, le=65535)
    auth_mode: AuthMode
    public_origin: str

    @field_validator("public_origin")
    @classmethod
    def check_public_origin(cls, v: str) -> str:
        return _validate_origin_url(v)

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
        if "POSTGRES_ADMIN_USER" in source or "POSTGRES_ADMIN_PASSWORD" in source:
            raise ValueError("Admin credentials supplied to healthcheck")
        return cls._from_values(
            postgres_host=source.get("POSTGRES_HOST", ""),
            postgres_port=_port(source.get("POSTGRES_PORT", "5432")),
            postgres_database=source.get("POSTGRES_DATABASE", ""),
            postgres_user=source.get("POSTGRES_USER", ""),
            postgres_password=SecretStr(source.get("POSTGRES_PASSWORD", "")),
            app_port=_port(source.get("APP_PORT", "8000")),
            auth_mode=source.get("AUTH_MODE", ""),
            public_origin=source.get("PUBLIC_ORIGIN", ""),
        )
