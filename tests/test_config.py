"""Tests for configuration loading and validation."""

import pytest
from pydantic import SecretStr, ValidationError

from graphrag.config import load_settings


def test_load_settings_combines_yaml_and_env_secrets(tmp_path):
    config_file = tmp_path / "config.yml"
    config_file.write_text(
        "neo4j_uri: bolt://db.example:7687\n"
        "neo4j_username: app-user\n"
        "neo4j_database: graphdb\n"
        "openai_model: example-model\n",
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text(
        "NEO4J_PASSWORD=db-secret\nOPENAI_API_KEY=api-secret\n",
        encoding="utf-8",
    )

    settings = load_settings(config_file, env_file)

    assert settings.neo4j_uri == "bolt://db.example:7687"
    assert settings.neo4j_username == "app-user"
    assert settings.neo4j_database == "graphdb"
    assert settings.openai_model == "example-model"
    assert isinstance(settings.neo4j_password, SecretStr)
    assert settings.neo4j_password.get_secret_value() == "db-secret"
    assert settings.openai_api_key.get_secret_value() == "api-secret"


def test_environment_overrides_dotenv_secret(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yml"
    config_file.write_text("{}\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("NEO4J_PASSWORD=file-secret\n", encoding="utf-8")
    monkeypatch.setenv("NEO4J_PASSWORD", "environment-secret")

    settings = load_settings(config_file, env_file)

    assert settings.neo4j_password.get_secret_value() == "environment-secret"


def test_unknown_yaml_setting_is_rejected(tmp_path):
    config_file = tmp_path / "config.yml"
    config_file.write_text("neo4j_urii: bolt://localhost:7687\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="neo4j_urii"):
        load_settings(config_file, tmp_path / ".env")


@pytest.mark.parametrize("setting", ["neo4j_password", "openai_api_key"])
def test_secrets_are_rejected_from_yaml(tmp_path, setting):
    config_file = tmp_path / "config.yml"
    config_file.write_text(f"{setting}: must-not-be-here\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Sensitive settings"):
        load_settings(config_file, tmp_path / ".env")


def test_non_mapping_yaml_is_rejected(tmp_path):
    config_file = tmp_path / "config.yml"
    config_file.write_text("- not\n- a\n- mapping\n", encoding="utf-8")

    with pytest.raises(ValueError, match="YAML mapping"):
        load_settings(config_file, tmp_path / ".env")
