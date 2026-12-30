"""Application settings loaded from environment / .env file."""

import functools
from datetime import date
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, populated from environment variables or a .env file."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    app_id: str
    pem_file: Path
    redirect_url: str = "https://localhost:8000/callback"
    api_origin: str = "https://api.enablebanking.com"

    # PocketSmith is optional and only required by ``persfin-cli --pocketsmith``.
    pocketsmith_developer_key: SecretStr | None = None
    pocketsmith_cutover_date: date | None = None
    pocketsmith_api_origin: str = "https://api.pocketsmith.com/v2"

    # Unattended sync: alerts, health signal, and where `login` copies sessions.
    ntfy_url: SecretStr | None = None
    healthcheck_url: SecretStr | None = None
    sync_host: str | None = None


@functools.cache
def get_settings() -> Settings:
    """Return the application settings, cached after the first call.

    Call ``get_settings.cache_clear()`` to force a fresh read (e.g. after
    changing env vars in a test).
    """
    return Settings()
