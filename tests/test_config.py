"""Tests for configuration loading and validation."""

import traceback
from pathlib import Path
from unittest.mock import mock_open

import pytest
from pydantic import SecretStr, ValidationError

from graphrag import config as configuration
from graphrag.config import load_llm_settings, load_settings
from graphrag.llm import open_provider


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


@pytest.mark.parametrize("setting", ["neo4j_password", "openai_api_key", "gemini_api_key", "GEMINI_API_KEY"])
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


@pytest.mark.parametrize("document", ["", "# Only a comment\n", "---\n# Empty document\n...\n", "{}\n"])
def test_empty_yaml_uses_defaults(tmp_path, document):
    config_file = tmp_path / "config.yml"
    config_file.write_text(document, encoding="utf-8")
    (tmp_path / ".env").write_text("NEO4J_PASSWORD=fixture-password\n", encoding="utf-8")
    settings = load_settings(config_file, tmp_path / ".env")
    assert settings.neo4j_database == "neo4j"
    assert settings.openai_model == configuration.DEFAULT_OPENAI_MODEL


@pytest.mark.parametrize(("document", "message"), [
    ("null", "YAML mapping"),
    ("!!null", "YAML mapping"),
    ("false", "YAML mapping"),
    ("0", "YAML mapping"),
    ("[]", "YAML mapping"),
    ('""', "YAML mapping"),
    ("!!set {llm_provider: null}", "YAML mapping"),
    ("llm_provider: gemini\nllm_provider: openai", "duplicate YAML setting"),
    ("llm_model: gemini-3.8-flash\nllm_model: gemini-3.6-flash", "duplicate YAML setting"),
    ("<<: {llm_provider: gemini, llm_provider: openai}", "duplicate YAML setting"),
])
def test_invalid_yaml_fails_before_provider_environment_lookup(tmp_path, monkeypatch, document, message):
    config_file = tmp_path / "config.yml"
    config_file.write_text(document, encoding="utf-8")

    def unexpected_environment(**_kwargs):
        pytest.fail("Invalid YAML reached the provider environment lookup.")

    monkeypatch.setattr(configuration, "_LLMEnvironment", unexpected_environment)
    with pytest.raises(ValueError, match=message):
        with open_provider(live=True, config_path=config_file, env_file=tmp_path / ".env"):
            pytest.fail("Invalid YAML opened a provider.")


@pytest.mark.parametrize("entry_point", ["database", "provider"])
@pytest.mark.parametrize("document", [
    pytest.param(b"openai_api_key: [private-marker", id="syntax"),
    pytest.param(b"openai_api_key: *private-marker", id="undefined-alias"),
    pytest.param(br'openai_api_key: "private-marker\UFFFFFFFF"', id="scanner-overflow"),
    pytest.param(b"openai_api_key: !!int private-marker", id="invalid-integer"),
    pytest.param(b"openai_api_key: !!int ''", id="empty-integer"),
    pytest.param(b"openai_api_key: !!bool private-marker", id="invalid-boolean"),
    pytest.param(b"openai_api_key: !!timestamp private-marker", id="invalid-timestamp"),
    pytest.param(b"openai_api_key: !!timestamp {=: private-marker}", id="timestamp-mapping"),
    pytest.param(
        b"openai_api_key: !!float " + b":".join([b"1"] * 180),
        id="constructor-overflow",
    ),
    pytest.param(b"openai_api_key: !private-marker value", id="undefined-tag"),
    pytest.param(b"openai_api_key: !!omap private-marker", id="deferred-ordered-map"),
    pytest.param(
        b"openai_api_key: &private-marker !!timestamp {=: *private-marker}",
        id="recursive-timestamp",
    ),
    pytest.param(b"openai_api_key: " + b"[" * 600 + b"private-marker" + b"]" * 600, id="nested-sequence"),
    pytest.param(b"openai_api_key: private-marker\xff", id="invalid-utf8"),
])
def test_yaml_exceptions_are_sanitized_before_environment_lookup(
    tmp_path, monkeypatch, caplog, entry_point, document
):
    config_file = tmp_path / "config.yml"
    config_file.write_bytes(document)
    env_file = tmp_path / "unused.env"

    def unexpected_settings(**_kwargs):
        pytest.fail("Invalid YAML reached environment or credential lookup.")

    for name in ("Settings", "_LLMEnvironment", "_ProviderCredential"):
        monkeypatch.setattr(configuration, name, unexpected_settings)
    caplog.set_level("DEBUG")
    with pytest.raises(ValueError) as error:
        if entry_point == "database":
            load_settings(config_file, env_file)
        else:
            with open_provider(live=True, config_path=config_file, env_file=env_file):
                pytest.fail("Invalid YAML opened a provider.")

    assert str(error.value) == "config.yml contains invalid YAML."
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert "private-marker" not in "".join(traceback.format_exception(error.value))
    assert "private-marker" not in caplog.text


def test_missing_yaml_file_preserves_file_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "missing.yml", tmp_path / "unused.env")


def test_yaml_read_failure_preserves_io_error(tmp_path, monkeypatch):
    open_config = mock_open()
    read_error = OSError("test read failure")
    open_config.return_value.read.side_effect = read_error
    monkeypatch.setattr(Path, "open", open_config)

    with pytest.raises(OSError) as error:
        load_settings(tmp_path / "config.yml", tmp_path / "unused.env")
    assert error.value is read_error


@pytest.mark.parametrize(("method", "error_type"), [
    ("get_single_node", TypeError),
    ("construct_document", RuntimeError),
    ("dispose", ValueError),
])
def test_yaml_loader_propagates_unexpected_errors(tmp_path, monkeypatch, method, error_type):
    config_file = tmp_path / "config.yml"
    config_file.write_text("{}", encoding="utf-8")
    unexpected = error_type("test loader failure")

    def fail(*args):
        raise unexpected

    monkeypatch.setattr(configuration._SettingsLoader, method, fail)
    with pytest.raises(error_type) as error:
        load_settings(config_file, tmp_path / "unused.env")
    assert error.value is unexpected


def test_yaml_explicit_setting_overrides_merged_default(tmp_path):
    config_file = tmp_path / "config.yml"
    config_file.write_text(
        '<<: {neo4j_database: inherited, neo4j_username: merged-user}\n'
        'neo4j_database: explicit\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("NEO4J_PASSWORD=fixture-password\n", encoding="utf-8")
    settings = load_settings(config_file, tmp_path / ".env")
    assert settings.neo4j_database == "explicit"
    assert settings.neo4j_username == "merged-user"


@pytest.fixture
def llm_config(tmp_path, monkeypatch):
    for name in ("llm_provider", "llm_model", "gemini_api_key", "openai_api_key"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    config = tmp_path / "config.yml"
    dotenv = tmp_path / "test.env"
    config.write_text("{}\n", encoding="utf-8")
    dotenv.write_text("GEMINI_API_KEY=fake-gemini\n", encoding="utf-8")
    return config, dotenv


def test_llm_precedence_keeps_database_yaml_precedence(llm_config, monkeypatch):
    config, dotenv = llm_config
    config.write_text(
        "llm_provider: gemini\nllm_model: gemini-3.6-flash\n"
        "openai_model: gpt-5.4-mini\nneo4j_username: yaml-user\n",
        encoding="utf-8",
    )
    options = dict(live=True, confirm_gemini_free_tier=True, config_path=config, env_file=dotenv)
    assert load_llm_settings(**options).model == "gemini-3.6-flash"
    dotenv.write_text("LLM_MODEL=gemini-3.8-flash\nGEMINI_API_KEY=file-key\n", encoding="utf-8")
    assert load_llm_settings(**options).model == "gemini-3.8-flash"
    monkeypatch.setenv("LLM_MODEL", "gemini-3.6-flash")
    monkeypatch.setenv("GEMINI_API_KEY", "environment-key")
    monkeypatch.setenv("NEO4J_USERNAME", "ignored-user")
    monkeypatch.setenv("NEO4J_PASSWORD", "fixture-password")
    selected = load_llm_settings(**options)
    assert selected.model == "gemini-3.6-flash"
    assert selected.api_key.get_secret_value() == "environment-key"
    assert "environment-key" not in repr(selected)
    assert load_settings(config, dotenv).neo4j_username == "yaml-user"


def test_llm_switch_ignores_yaml_model_for_other_provider(llm_config, monkeypatch):
    config, dotenv = llm_config
    config.write_text("llm_model: gemini-3.6-flash\nopenai_model: gpt-5.4-mini\n", encoding="utf-8")
    dotenv.write_text("LLM_PROVIDER=openai\nOPENAI_API_KEY=fake-openai\n", encoding="utf-8")
    with pytest.raises(ValueError, match="--allow-paid"):
        load_llm_settings(live=True, config_path=config, env_file=dotenv)
    selected = load_llm_settings(live=True, allow_paid=True, config_path=config, env_file=dotenv)
    assert (selected.provider, selected.model) == ("openai", "gpt-5.4-mini")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.8-flash")
    with pytest.raises(ValueError, match="Gemini model"):
        load_llm_settings(live=True, allow_paid=True, config_path=config, env_file=dotenv)
    monkeypatch.delenv("LLM_MODEL")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        load_llm_settings(live=True, confirm_gemini_free_tier=True, config_path=config, env_file=dotenv)


@pytest.mark.parametrize(("field", "value", "message"), [
    ("LLM_PROVIDER", "", "LLM_PROVIDER"),
    ("LLM_PROVIDER", "unknown", "LLM_PROVIDER"),
    ("LLM_MODEL", "", "LLM_MODEL"),
    ("LLM_MODEL", "gemini-paid", "allowlist"),
    ("GEMINI_API_KEY", "", "GEMINI_API_KEY"),
])
def test_llm_rejects_invalid_explicit_overrides(llm_config, monkeypatch, field, value, message):
    config, dotenv = llm_config
    monkeypatch.setenv(field, value)
    with pytest.raises(ValueError, match=message):
        load_llm_settings(live=True, confirm_gemini_free_tier=True, config_path=config, env_file=dotenv)


def test_llm_live_gate_precedes_reading_configuration(llm_config):
    config, dotenv = llm_config
    selected = load_llm_settings(
        live=True, confirm_gemini_free_tier=True, config_path=config, env_file=dotenv
    )
    assert selected.model == "gemini-3.8-flash"
    with pytest.raises(ValueError, match="--live"):
        load_llm_settings(config_path=config.with_name("missing.yml"), env_file=dotenv)
    with pytest.raises(ValueError, match="only to OpenAI"):
        load_llm_settings(live=True, allow_paid=True, config_path=config, env_file=dotenv)


def test_factory_paid_gate_precedes_loading_selected_credential(llm_config, monkeypatch):
    config, dotenv = llm_config
    dotenv.write_text("LLM_PROVIDER=openai\nOPENAI_API_KEY=fake-openai\n", encoding="utf-8")

    def unexpected_credentials(**_kwargs):
        pytest.fail("A credential was loaded before paid authorization.")

    monkeypatch.setattr(configuration, "_ProviderCredential", unexpected_credentials)
    with pytest.raises(ValueError, match="--allow-paid"):
        with open_provider(live=True, config_path=config, env_file=dotenv):
            pytest.fail("An unauthorized provider was opened.")


def test_gemini_factory_confirmation_is_explicit_and_precedes_credential_loading(
    llm_config, monkeypatch
):
    config, dotenv = llm_config
    dotenv.write_text("GEMINI_API_KEY=fake-file\nCONFIRM_GEMINI_FREE_TIER=true\n", encoding="utf-8")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-process")
    monkeypatch.setenv("CONFIRM_GEMINI_FREE_TIER", "true")

    def unexpected_credentials(**_kwargs):
        pytest.fail("A credential was loaded before Gemini confirmation.")

    monkeypatch.setattr(configuration, "_ProviderCredential", unexpected_credentials)
    with pytest.raises(ValueError, match="--confirm-gemini-free-tier"):
        with open_provider(live=True, config_path=config, env_file=dotenv):
            pytest.fail("An unconfirmed provider was opened.")


def test_openai_rejects_gemini_confirmation(llm_config, monkeypatch):
    config, dotenv = llm_config
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(ValueError, match="only to Gemini"):
        load_llm_settings(
            live=True, allow_paid=True, confirm_gemini_free_tier=True,
            config_path=config, env_file=dotenv,
        )


@pytest.mark.parametrize("flag", ["live", "allow_paid", "confirm_gemini_free_tier"])
def test_model_authorization_rejects_truthy_nonbooleans(flag):
    options = {"live": True, flag: "false"}
    with pytest.raises(ValueError, match="must be booleans"):
        load_llm_settings(**options)
