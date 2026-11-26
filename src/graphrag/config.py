"""Validated application configuration from YAML and environment secrets."""

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ApplicationConfig(BaseModel):
    """Non-secret application settings stored in config.yml."""

    model_config = ConfigDict(extra="forbid")

    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_username: str = "neo4j"
    neo4j_database: str = "neo4j"
    openai_model: str = "gpt-4.1-mini"


class Settings(BaseSettings):
    """Runtime settings; credentials are only read from environment/.env."""

    model_config = SettingsConfigDict(env_file=None, env_prefix="", extra="ignore")

    neo4j_uri: str
    neo4j_username: str
    neo4j_password: SecretStr = SecretStr("change-this-local-password")
    neo4j_database: str
    openai_api_key: SecretStr | None = None
    openai_model: str


def load_settings(
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
) -> Settings:
    """Load YAML defaults and overlay sensitive values from environment/.env."""

    config_path = Path(config_path) if config_path else PROJECT_ROOT / "config.yml"
    env_file = Path(env_file) if env_file else PROJECT_ROOT / ".env"
    with config_path.open("r", encoding="utf-8") as stream:
        config_data: Any = yaml.safe_load(stream) or {}

    if not isinstance(config_data, dict):
        raise ValueError("config.yml must contain a YAML mapping of settings.")

    forbidden = {"openai_api_key", "neo4j_password"}.intersection(config_data)
    if forbidden:
        names = ", ".join(sorted(forbidden))
        raise ValueError(f"Sensitive settings must be stored in .env, not config.yml: {names}")

    validated_config = ApplicationConfig.model_validate(config_data)
    return Settings(
        **validated_config.model_dump(),
        _env_file=env_file,
        _env_file_encoding="utf-8",
    )


def get_settings() -> Settings:
    """Load current settings; environment changes are respected between calls."""

    return load_settings()
