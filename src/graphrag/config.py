"""Validated application configuration from YAML and environment secrets."""

from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import re
from typing import Any, Literal, TextIO
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from yaml.nodes import MappingNode, ScalarNode

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ProviderName = Literal["gemini", "openai"]
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")


class LLMConfigIssue(Enum):
    """Fixed diagnostics safe to display without including configuration values."""

    FLAG_TYPE = "Model authorization flags must be booleans."
    LIVE = "Live model requests require --live."
    PROVIDER = "LLM_PROVIDER must be gemini or openai."
    OPENAI_AUTH = "OpenAI requires --allow-paid."
    GEMINI_ONLY = "--confirm-gemini-free-tier applies only to Gemini."
    OPENAI_ONLY = "--allow-paid applies only to OpenAI."
    GEMINI_AUTH = "Gemini requires --confirm-gemini-free-tier for the selected key's project."
    MODEL_ID = "LLM_MODEL must be a nonempty model ID."
    GEMINI_MODEL = "The Gemini model must be in the configured Free Tier allowlist."
    OPENAI_MODEL = "LLM_MODEL is a Gemini model. Set or clear it for OpenAI."
    MISSING_OPENAI_KEY = "OPENAI_API_KEY is required."
    MISSING_GEMINI_KEY = "GEMINI_API_KEY is required."
    INVALID_OPENAI_KEY = "OPENAI_API_KEY must be a nonempty API key without whitespace."
    INVALID_GEMINI_KEY = "GEMINI_API_KEY must be a nonempty API key without whitespace."


class LLMConfigurationError(ValueError):
    def __init__(self, issue: LLMConfigIssue):
        self.issue = issue
        super().__init__(issue.value)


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


class LocalDatabaseSettings(BaseSettings):
    """Local synthetic development only."""

    model_config = SettingsConfigDict(env_file=None, env_prefix="", extra="ignore", hide_input_in_errors=True)

    neo4j_uri: str
    neo4j_username: str
    neo4j_password: SecretStr
    neo4j_database: str

    @field_validator("neo4j_password")
    @classmethod
    def require_password(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("An explicit database password is required.")
        return value


class Settings(LocalDatabaseSettings):
    """Compatibility settings for existing local Python callers."""

    openai_api_key: SecretStr | None = None
    openai_model: str


class DatabasePurpose(Enum):
    SCHEMA = "SCHEMA"
    INGESTION = "INGESTION"
    RETRIEVAL = "RETRIEVAL"


@dataclass(frozen=True, slots=True, repr=False)
class GovernedDatabaseSettings:
    purpose: DatabasePurpose
    neo4j_uri: str
    neo4j_username: str
    neo4j_password: SecretStr
    neo4j_database: str


def _secure_endpoint(uri: str) -> bool:
    if not re.fullmatch(r"(?:neo4j|bolt)\+s://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?/?", uri):
        return False
    try:
        endpoint = urlsplit(uri)
        return bool(endpoint.hostname) and endpoint.port != 0
    except ValueError:
        return False


def load_governed_database(purpose: DatabasePurpose) -> GovernedDatabaseSettings:
    """Read exactly one process credential set. Never consult local defaults or dotenv."""
    if type(purpose) is not DatabasePurpose:
        raise ValueError("Invalid database purpose.")
    prefix = f"GRAPHRAG_NEO4J_{purpose.value}_"
    uri, username, password, database = (
        os.environ.get(prefix + field, "") for field in ("URI", "USERNAME", "PASSWORD", "DATABASE")
    )
    if (
        not _secure_endpoint(uri)
        or not password.strip()
        or any(not v or v != v.strip() or not v.isprintable() for v in (username, database))
    ):
        raise ValueError("Invalid or missing governed database configuration.")
    return GovernedDatabaseSettings(purpose, uri, username, SecretStr(password), database)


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

    def __init__(self, stream, label):
        super().__init__(stream)
        self._label = label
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
                raise _YAMLConfigError(f"{self._label} contains a duplicate YAML setting.")
            keys.add(key)
        super().flatten_mapping(node)
        self._flattened_mappings.add(node)


def _read_yaml_document(stream: TextIO, *, synthetic: bool = False) -> Any:
    """Use a fixed diagnostic label even for caller-supplied paths."""
    label = "synthetic_data.yml" if synthetic else "config.yml"
    loader = None
    try:
        try:
            loader = _SettingsLoader(stream, label)
            root = loader.get_single_node()
        except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
            # Scanning can raise native decoding and numeric conversion errors.
            pass
        else:
            # PyYAML represents an empty document with explicit markers as a zero-width scalar.
            if root is None or root.start_mark.index == root.end_mark.index:
                if synthetic:
                    raise _YAMLConfigError("synthetic_data.yml must contain a YAML mapping")
                return {}
            if not isinstance(root, MappingNode):
                raise _YAMLConfigError(f"{label} must contain a YAML mapping of settings.")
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
    raise ValueError(f"{label} contains invalid YAML.") from None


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


def load_local_database(
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
) -> LocalDatabaseSettings:
    """Resolve local CLI database settings without adding provider keys to the result."""
    config = _load_application_config(config_path)
    return LocalDatabaseSettings(
        neo4j_uri=config.neo4j_uri, neo4j_username=config.neo4j_username,
        neo4j_database=config.neo4j_database, _env_file=env_file or PROJECT_ROOT / ".env",
        _env_file_encoding="utf-8",
    )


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
        raise LLMConfigurationError(LLMConfigIssue.FLAG_TYPE)
    if not live:
        raise LLMConfigurationError(LLMConfigIssue.LIVE)

    config = _load_application_config(config_path)
    env_file = Path(env_file) if env_file else PROJECT_ROOT / ".env"
    runtime = _LLMEnvironment(_env_file=env_file, _env_file_encoding="utf-8")
    provider = runtime.llm_provider if runtime.llm_provider is not None else config.llm_provider
    if provider not in ("gemini", "openai"):
        raise LLMConfigurationError(LLMConfigIssue.PROVIDER)
    if provider == "openai" and not allow_paid:
        raise LLMConfigurationError(LLMConfigIssue.OPENAI_AUTH)
    if provider == "openai" and confirm_gemini_free_tier:
        raise LLMConfigurationError(LLMConfigIssue.GEMINI_ONLY)
    if provider == "gemini" and allow_paid:
        raise LLMConfigurationError(LLMConfigIssue.OPENAI_ONLY)
    if provider == "gemini" and not confirm_gemini_free_tier:
        raise LLMConfigurationError(LLMConfigIssue.GEMINI_AUTH)

    model = runtime.llm_model
    if model is None and provider == config.llm_provider:
        model = config.llm_model
    if model is None:
        model = DEFAULT_GEMINI_MODEL if provider == "gemini" else config.openai_model
    if not _MODEL_ID.fullmatch(model):
        raise LLMConfigurationError(LLMConfigIssue.MODEL_ID)
    if provider == "gemini" and (
        not model.startswith("gemini-") or model not in config.gemini_free_models
    ):
        raise LLMConfigurationError(LLMConfigIssue.GEMINI_MODEL)
    if provider == "openai" and model.lower().startswith("gemini-"):
        raise LLMConfigurationError(LLMConfigIssue.OPENAI_MODEL)

    key_prefix = f"{provider.upper()}_"
    key = _ProviderCredential(
        _env_prefix=key_prefix, _env_file=env_file, _env_file_encoding="utf-8"
    ).api_key
    if key is None:
        raise LLMConfigurationError(
            LLMConfigIssue.MISSING_OPENAI_KEY if provider == "openai" else LLMConfigIssue.MISSING_GEMINI_KEY
        )
    value = key.get_secret_value()
    if not value or not value.isascii() or any(not 33 <= ord(char) <= 126 for char in value):
        raise LLMConfigurationError(
            LLMConfigIssue.INVALID_OPENAI_KEY if provider == "openai" else LLMConfigIssue.INVALID_GEMINI_KEY
        )
    return LLMSettings(provider, model, key)


def get_settings() -> Settings:
    """Load current settings; environment changes are respected between calls."""

    return load_settings()
