"""Offline database access boundaries."""

import os
from pathlib import Path
from unittest.mock import MagicMock, call

import pytest
import yaml
from neo4j import READ_ACCESS

from graphrag import database
from graphrag.config import DatabasePurpose, load_governed_database, load_local_database, load_settings
from graphrag.constraints import constraint_name
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS


@pytest.fixture
def configured(monkeypatch):
    for purpose in DatabasePurpose:
        prefix = f"GRAPHRAG_NEO4J_{purpose.value}_"
        role = purpose.value.lower()
        monkeypatch.setenv(prefix + "URI", f"neo4j+s://{role}.example:7687")
        monkeypatch.setenv(prefix + "DATABASE", f"{role}-graph")
        monkeypatch.setenv(prefix + "USERNAME", f"{role}-service")
        monkeypatch.setenv(prefix + "PASSWORD", f"{role}-secret")
    monkeypatch.setenv("NEO4J_PASSWORD", "unrelated-local-secret")
    factory = MagicMock()
    monkeypatch.setattr(database.GraphDatabase, "driver", factory)
    return factory


@pytest.mark.parametrize("purpose", list(DatabasePurpose))
def test_only_selected_environment_keys_are_requested(configured, monkeypatch, purpose):
    prefix = f"GRAPHRAG_NEO4J_{purpose.value}_"
    requested = []
    get = os.environ.get

    def observe(key, default=None):
        requested.append(key)
        return get(key, default)

    with monkeypatch.context() as patch:
        patch.setattr(os.environ, "get", observe)
        settings = load_governed_database(purpose)
    assert requested == [prefix + field for field in ("URI", "USERNAME", "PASSWORD", "DATABASE")]
    assert settings.purpose is purpose
    assert "secret" not in repr(settings)


@pytest.mark.parametrize("purpose", list(DatabasePurpose))
@pytest.mark.parametrize("field", ["URI", "USERNAME", "PASSWORD", "DATABASE"])
def test_no_fallback_to_local_or_other_service(configured, monkeypatch, purpose, field):
    monkeypatch.delenv(f"GRAPHRAG_NEO4J_{purpose.value}_{field}")
    with pytest.raises(ValueError, match="missing governed"):
        load_governed_database(purpose)
    configured.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("URI", "bolt://host"), ("URI", "neo4j+ssc://host"), ("URI", "bolt+s://user:secret@host"),
    ("URI", "bolt+s://host?key=secret"), ("URI", "bolt+s://host:65536"),
    ("URI", "bolt+s://host:0"), ("URI", "bolt+s://[:::]"), ("URI", "bolt+s://host/path"),
    ("USERNAME", "  "), ("DATABASE", "db\n"), ("PASSWORD", " \t"),
])
def test_invalid_governed_settings_fail_before_driver(configured, monkeypatch, field, value):
    monkeypatch.setenv("GRAPHRAG_NEO4J_RETRIEVAL_" + field, value)
    with pytest.raises(ValueError) as error:
        with database.retrieval_session():
            pytest.fail("Invalid configuration opened a session")
    assert "secret" not in str(error.value)
    configured.assert_not_called()


def test_purpose_must_be_explicit_enum(configured):
    with pytest.raises(ValueError):
        load_governed_database("SCHEMA")


@pytest.mark.parametrize("load", [load_local_database, load_settings])
@pytest.mark.parametrize("password", [None, "", "   "])
def test_local_password_required(tmp_path, monkeypatch, load, password):
    config = tmp_path / "config.yml"
    config.write_text("{}")
    for key in ("neo4j_password", "NEO4J_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    if password is not None:
        monkeypatch.setenv("NEO4J_PASSWORD", password)
    with pytest.raises(ValueError):
        load(config, tmp_path / "unused.env")


def test_local_cli_excludes_provider_secrets(tmp_path, configured, monkeypatch):
    config = tmp_path / "config.yml"
    config.write_text("neo4j_database: local")
    monkeypatch.setenv("OPENAI_API_KEY", "provider-secret")
    settings = load_local_database(config, tmp_path / "unused.env")
    assert set(settings.model_dump()) == {"neo4j_database", "neo4j_uri", "neo4j_username", "neo4j_password"}
    assert settings.neo4j_database == "local"
    assert settings.neo4j_password.get_secret_value() == "unrelated-local-secret"


def resources(factory):
    driver = factory.return_value.__enter__.return_value
    session = driver.session.return_value.__enter__.return_value
    session.run.return_value.data.return_value = [
        dict(name=constraint_name(label, key), type="UNIQUENESS", labelsOrTypes=[label], properties=[key])
        for label, key in ENTITY_ID_FIELDS.items()
    ]
    session.execute_read.side_effect = lambda work: work(session)
    return driver, session


@pytest.mark.parametrize("role", ["schema", "ingestion", "retrieval"])
def test_governed_operations_route_to_their_own_credentials(configured, role):
    driver, session = resources(configured)
    options = {}
    if role == "schema":
        database.initialize_governed_constraints()
        queries = [item.args[0] for item in session.run.call_args_list]
        assert len(queries) == len(ENTITY_ID_FIELDS) + 1
        assert all(q.startswith("CREATE CONSTRAINT ") for q in queries[:-1])
        assert queries[-1] == "SHOW CONSTRAINTS"
    elif role == "ingestion":
        with database.ingestion_session() as writer:
            assert writer is session
            assert session.run.call_args_list == [call("SHOW CONSTRAINTS")]
            session.execute_write.assert_not_called()
    else:
        options["default_access_mode"] = READ_ACCESS
        with database.retrieval_session() as reader:
            assert reader is session
            assert session.method_calls == []
    configured.assert_called_once_with(f"neo4j+s://{role}.example:7687", auth=(f"{role}-service", f"{role}-secret"))
    driver.session.assert_called_once_with(database=f"{role}-graph", **options)
    driver.session.return_value.__exit__.assert_called_once()
    configured.return_value.__exit__.assert_called_once()


@pytest.mark.parametrize("failure", ["schema", "driver", "cleanup"])
def test_governed_failure_sanitized(configured, failure):
    driver, session = resources(configured)
    if failure == "schema":
        session.run.return_value.data.return_value = []
    elif failure == "driver":
        configured.side_effect = RuntimeError("driver-secret")
    else:
        driver.session.return_value.__exit__.side_effect = RuntimeError("cleanup-secret")
    with pytest.raises(database.DatabaseAccessError) as error:
        with database.ingestion_session():
            assert failure == "cleanup"
    assert isinstance(error.value, database.DatabaseCleanupError) == (failure == "cleanup")
    assert error.value.__context__ is None
    assert "secret" not in str(error.value)
    session.execute_write.assert_not_called()
    if failure != "driver":
        configured.return_value.__exit__.assert_called_once()


@pytest.mark.parametrize("cleanup_failure", [True, False])
def test_caller_failure_survives_cleanup(configured, cleanup_failure):
    driver, _ = resources(configured)
    if cleanup_failure:
        driver.session.return_value.__exit__.side_effect = RuntimeError("cleanup-secret")
    primary = RuntimeError("confirmed progress")
    with pytest.raises(RuntimeError) as error:
        with database.ingestion_session():
            raise primary
    assert error.value is primary
    assert primary.__context__ is None


@pytest.mark.parametrize("suppressor", ["session", "driver"])
@pytest.mark.parametrize("stage", ["schema", "caller"])
def test_suppressed_failure_cannot_signal_success(configured, suppressor, stage):
    driver, session = resources(configured)
    resource = driver.session.return_value if suppressor == "session" else configured.return_value
    resource.__exit__.return_value = True
    if stage == "schema":
        session.run.return_value.data.return_value = []
        with pytest.raises(database.DatabaseAccessError):
            with database.ingestion_session():
                pytest.fail("Schema check failed")
    else:
        primary = RuntimeError("confirmed progress")
        with pytest.raises(RuntimeError) as error:
            with database.ingestion_session():
                raise primary
        assert error.value is primary


def test_suppressed_session_cleanup_after_success_is_still_uncertain(configured):
    driver, _ = resources(configured)
    driver.session.return_value.__exit__.side_effect = RuntimeError("cleanup-secret")
    configured.return_value.__exit__.return_value = True
    with pytest.raises(database.DatabaseCleanupError) as error:
        with database.retrieval_session():
            pass
    assert error.value.__context__ is None


def test_local_compose_limits_exposure():
    service = yaml.safe_load((Path(__file__).parents[1] / "docker-compose.yml").read_text())["services"]["neo4j"]
    assert service["ports"] == ["127.0.0.1:7474:7474", "127.0.0.1:7687:7687"]
    assert "${NEO4J_PASSWORD:?" in service["environment"]["NEO4J_AUTH"]
    command = service["healthcheck"]["test"][1]
    assert 'NEO4J_PASSWORD="$${NEO4J_AUTH#*/}"' in command
    assert " -p " not in command and "${NEO4J_PASSWORD" not in command
