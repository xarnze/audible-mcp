import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from audible.localization import LOCALE_TEMPLATES
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MARKETPLACES = {data["country_code"]: data["domain"] for data in LOCALE_TEMPLATES.values()}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    audible_marketplace: str = "uk"
    audible_sync_interval_seconds: int = Field(default=1800, ge=60)
    audible_auth_file: Path = Path("data/auth/audible.json")
    database_path: Path = Path("data/audible.db")
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(default=8080, ge=1, le=65535)
    mcp_auth_token: SecretStr | None = None
    mcp_auth_token_file: Path | None = None
    mcp_allowed_hosts: str = "localhost,127.0.0.1,audible-mcp"
    mcp_allowed_origins: str = ""
    default_timezone: str = "Europe/London"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    catalogue_cache_ttl_seconds: int = Field(default=21600, ge=60)

    @field_validator("audible_marketplace")
    @classmethod
    def known_marketplace(cls, value: str) -> str:
        value = value.lower()
        if value not in MARKETPLACES:
            raise ValueError("unsupported Audible marketplace")
        return value

    @field_validator("default_timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("use an IANA timezone, e.g. Europe/London") from None
        return value

    @field_validator("mcp_allowed_hosts", "mcp_allowed_origins")
    @classmethod
    def no_wildcards(cls, value: str) -> str:
        if "*" in value:
            raise ValueError("use exact hosts and origins")
        return value

    @property
    def hosts(self) -> set[str]:
        hosts = {value.strip().lower() for value in self.mcp_allowed_hosts.split(",")}
        hosts.discard("")
        if not hosts or any(not re.fullmatch(r"[a-z0-9.\-]+", host) for host in hosts):
            raise ValueError(
                "MCP_ALLOWED_HOSTS must list DNS names or IPv4 addresses without ports"
            )
        return hosts

    @property
    def origins(self) -> set[str]:
        origins = {value.strip() for value in self.mcp_allowed_origins.split(",")} - {""}
        for origin in origins:
            url = urlsplit(origin)
            if url.scheme not in {"http", "https"} or origin != f"{url.scheme}://{url.netloc}":
                raise ValueError("MCP_ALLOWED_ORIGINS must list exact HTTP(S) origins")
            if not url.hostname or url.username is not None:
                raise ValueError("invalid origin in MCP_ALLOWED_ORIGINS")
        return origins

    def service_token(self) -> bytes:
        token = self.mcp_auth_token.get_secret_value() if self.mcp_auth_token else ""
        if self.mcp_auth_token_file:
            if token:
                raise ValueError("set only one of MCP_AUTH_TOKEN and MCP_AUTH_TOKEN_FILE")
            try:
                token = self.mcp_auth_token_file.read_text().strip()
            except (OSError, UnicodeError):
                raise ValueError("cannot read MCP_AUTH_TOKEN_FILE") from None
        if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{32,512}", token):
            raise ValueError("set a strong MCP_AUTH_TOKEN (32–512 bearer-token characters)")
        return token.encode("ascii")
