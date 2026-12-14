"""Bootstrap settings: only what is needed before the database is reachable. Everything else lives in the DB."""
from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BootstrapSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    database_url: str = Field(default="", validation_alias="DATABASE_URL")
    db_schema: str | None = Field(default=None, validation_alias="MM_DB_SCHEMA")  # tests / side-by-side installs
    auto_migrate: bool = Field(default=True, validation_alias="MM_AUTO_MIGRATE")
    data_dir: str = Field(default="/data", validation_alias="MM_DATA_DIR")  # trash, run state

    kavita_url: str = Field(default="", validation_alias="KAVITA_URL")
    kavita_api_key: str = Field(default="", validation_alias="KAVITA_API_KEY")
    suwayomi_url: str = Field(default="", validation_alias="SUWAYOMI_URL")
    suwayomi_username: str = Field(default="", validation_alias="SUWAYOMI_USERNAME")
    suwayomi_password: str = Field(default="", validation_alias="SUWAYOMI_PASSWORD")

    series_cache_ttl: float = Field(default=60.0, validation_alias="SERIES_CACHE_TTL")

    admin_username: str = Field(default="", validation_alias="ADMIN_USERNAME")
    admin_password: str = Field(default="", validation_alias="ADMIN_PASSWORD")
