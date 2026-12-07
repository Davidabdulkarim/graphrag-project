"""Validated application configuration from YAML and environment secrets."""

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Literal, TextIO

import yaml
from pydantic import BaseModel, ConfigDict, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from yaml.nodes import MappingNode, ScalarNode

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ProviderName = Literal["gemini", "openai"]
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")


class ApplicationConfig(BaseModel):
    """Non-secret application settings stored in config.yml."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_username: str = "neo4j"
    neo4j_database: str = "neo4j"
    openai_model: str = DEFAULT_OPENAI_MODEL
    llm_provider: str = "gemini"
    llm_model: str | None = None
    gemini_free_models: tuple[str, ...] = (DEFAULT_GEMINI_MODEL, "gemini-3.6-flash")


class Settings(BaseSettings):
    """Runtime settings; credentials are only read from environment/.env."""

    model_config = SettingsConfigDict(env_file=None, env_prefix="", extra="ignore")

    neo4j_uri: str
    neo4j_username: str
    neo4j_password: SecretStr = SecretStr("change-this-local-password")
    neo4j_database: str
    openai_api_key: SecretStr | None = None
    openai_model: str


class _LLMEnvironment(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)

    llm_provider: str | None = None
    llm_model: str | None = None


class _ProviderCredential(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)

    api_key: SecretStr | None = None


@dataclass(frozen=True)
class LLMSettings:
    provider: ProviderName
    model: str
    api_key: SecretStr


class _YAMLConfigError(ValueError):
    """A YAML validation failure with an application-owned diagnostic."""


class _SettingsLoader(yaml.SafeLoader):
    """Reject duplicate explicit keys while keeping YAML merge precedence."""

    def __init__(self, stream):
        super().__init__(stream)
        self._flattened_mappings: set[MappingNode] = set()

    def flatten_mapping(self, node: MappingNode) -> None:
        if node in self._flattened_mappings:
            return
        keys = set()
        for key_node, _ in node.value:
            if not isinstance(key_node, ScalarNode):
                continue  # The safe constructor handles invalid complex keys.
            if key_node.tag == "tag:yaml.org,2002:merge":
                key = (key_node.tag, key_node.value)
            elif key_node.tag == "tag:yaml.org,2002:value":
                key = key_node.value
            else:
                key = self.construct_object(key_node)
            if key in keys:
                raise _YAMLConfigError("config.yml contains a duplicate YAML setting.")
            keys.add(key)
        super().flatten_mapping(node)
        self._flattened_mappings.add(node)


def _read_yaml_document(stream: TextIO) -> Any:
    loader = None
    try:
        try:
            loader = _SettingsLoader(stream)
            root = loader.get_single_node()
        except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
            # Scanning can raise native decoding and numeric conversion errors.
            pass
        else:
            # PyYAML represents an empty document with explicit markers as a zero-width scalar.
            if root is None or root.start_mark.index == root.end_mark.index:
                return {}
            if not isinstance(root, MappingNode):
                raise _YAMLConfigError("config.yml must contain a YAML mapping of settings.")
            try:
                return loader.construct_document(root)
            except _YAMLConfigError:
                raise
            except (
                yaml.YAMLError, ValueError, OverflowError, RecursionError,
                IndexError, KeyError, AttributeError, TypeError,
            ):
                # Malformed explicit tags and mapping keys can raise native errors.
                pass
    finally:
        if loader is not None:
            loader.dispose()

    # Raise outside the handlers so YAML source details are absent from the exception chain.
    raise ValueError("config.yml contains invalid YAML.") from None


def _load_application_config(config_path: str | Path | None) -> ApplicationConfig:
    config_path = Path(config_path) if config_path else PROJECT_ROOT / "config.yml"
    with config_path.open("r", encoding="utf-8") as stream:
        config_data = _read_yaml_document(stream)

    if not isinstance(config_data, dict):
        raise ValueError("config.yml must contain a YAML mapping of settings.")

    keys = {key.casefold() for key in config_data if isinstance(key, str)}
    forbidden = {"gemini_api_key", "openai_api_key", "neo4j_password"} & keys
    if forbidden:
        names = ", ".join(sorted(forbidden))
        raise ValueError(f"Sensitive settings must be stored in .env, not config.yml: {names}")

    return ApplicationConfig.model_validate(config_data)


def load_settings(
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
) -> Settings:
    """Preserve YAML precedence for existing database settings."""
    config = _load_application_config(config_path)
    env_file = Path(env_file) if env_file else PROJECT_ROOT / ".env"
    return Settings(
        **config.model_dump(include={"neo4j_uri", "neo4j_username", "neo4j_database", "openai_model"}),
        _env_file=env_file,
        _env_file_encoding="utf-8",
    )


def load_llm_settings(
    *,
    live: bool = False,
    allow_paid: bool = False,
    confirm_gemini_free_tier: bool = False,
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
) -> LLMSettings:
    """Resolve the live provider and require authorization before using its key."""
    if any(type(flag) is not bool for flag in (live, allow_paid, confirm_gemini_free_tier)):
        raise ValueError("Model authorization flags must be booleans.")
    if not live:
        raise ValueError("Live model requests require --live.")

    config = _load_application_config(config_path)
    env_file = Path(env_file) if env_file else PROJECT_ROOT / ".env"
    runtime = _LLMEnvironment(_env_file=env_file, _env_file_encoding="utf-8")
    provider = runtime.llm_provider if runtime.llm_provider is not None else config.llm_provider
    if provider not in ("gemini", "openai"):
        raise ValueError("LLM_PROVIDER must be gemini or openai.")
    if provider == "openai" and not allow_paid:
        raise ValueError("OpenAI requires --allow-paid.")
    if provider == "openai" and confirm_gemini_free_tier:
        raise ValueError("--confirm-gemini-free-tier applies only to Gemini.")
    if provider == "gemini" and allow_paid:
        raise ValueError("--allow-paid applies only to OpenAI.")
    if provider == "gemini" and not confirm_gemini_free_tier:
        raise ValueError("Gemini requires --confirm-gemini-free-tier for the selected key's project.")

    model = runtime.llm_model
    if model is None and provider == config.llm_provider:
        model = config.llm_model
    if model is None:
        model = DEFAULT_GEMINI_MODEL if provider == "gemini" else config.openai_model
    if not _MODEL_ID.fullmatch(model):
        raise ValueError("LLM_MODEL must be a nonempty model ID.")
    if provider == "gemini" and (
        not model.startswith("gemini-") or model not in config.gemini_free_models
    ):
        raise ValueError("The Gemini model must be in the configured Free Tier allowlist.")
    if provider == "openai" and model.lower().startswith("gemini-"):
        raise ValueError("LLM_MODEL is a Gemini model. Set or clear it for OpenAI.")

    key_prefix = f"{provider.upper()}_"
    key_name = f"{key_prefix}API_KEY"
    key = _ProviderCredential(
        _env_prefix=key_prefix, _env_file=env_file, _env_file_encoding="utf-8"
    ).api_key
    if key is None:
        raise ValueError(f"{key_name} is required.")
    value = key.get_secret_value()
    if not value or not value.isascii() or any(not 33 <= ord(char) <= 126 for char in value):
        raise ValueError(f"{key_name} must be a nonempty API key without whitespace.")
    return LLMSettings(provider, model, key)


def get_settings() -> Settings:
    """Load current settings; environment changes are respected between calls."""

    return load_settings()
