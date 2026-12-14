"""Bootstrap settings: only what is needed before the database is reachable. Everything else lives in the DB."""
from __future__ import annotations

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class BootstrapSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    database_url: str = Field(default="", validation_alias="DATABASE_URL")
    # 4.x keeps its tables in their own schema so a 3.x install can share the database (3.x uses `public`).
    # Set MM_DB_SCHEMA=public for a fresh database that 3.x never touched.
    db_schema: str | None = Field(default="mm4", validation_alias="MM_DB_SCHEMA")
    auto_migrate: bool = Field(default=True, validation_alias="MM_AUTO_MIGRATE")
    data_dir: str = Field(default="/data", validation_alias="MM_DATA_DIR")  # trash, run state

    kavita_url: str = Field(default="", validation_alias="KAVITA_URL")
    kavita_api_key: str = Field(default="", validation_alias="KAVITA_API_KEY")
    kavita_public_url: str = Field(default="", validation_alias="KAVITA_PUBLIC_URL")
    # decorative cover frames: your own images go in <frames_dir>/{adult,hentai,mature}/*.png. Default: the `frames`
    # folder next to config.yml (/config/frames); the built-in frame is used when that has none.
    frames_dir: str = Field(default="", validation_alias="MM_FRAMES_DIR")
    suwayomi_url: str = Field(default="", validation_alias="SUWAYOMI_URL")
    suwayomi_username: str = Field(default="", validation_alias="SUWAYOMI_USERNAME")
    suwayomi_password: str = Field(default="", validation_alias="SUWAYOMI_PASSWORD")

    series_cache_ttl: float = Field(default=60.0, validation_alias="SERIES_CACHE_TTL")

    admin_username: str = Field(default="", validation_alias="ADMIN_USERNAME")
    admin_password: str = Field(default="", validation_alias="ADMIN_PASSWORD")

    @model_validator(mode="after")
    def _compat(self):
        if not self.db_schema:
            self.db_schema = "mm4"
        if not self.database_url:  # 3.x style POSTGRES_HOST/USER/PASSWORD/DB variables still work
            from ..db import database_url_from_env
            self.database_url = database_url_from_env()
        return self
