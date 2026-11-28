"""Tests for CLI database connectivity checks."""

from unittest.mock import MagicMock

from pydantic import SecretStr

from graphrag import cli


def test_check_database_queries_configured_database(monkeypatch, capsys):
    settings = MagicMock(
        neo4j_uri="bolt://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password=SecretStr("test-password"),
        neo4j_database="test-db",
    )
    driver = MagicMock()
    session = MagicMock()
    driver.__enter__.return_value = driver
    driver.session.return_value.__enter__.return_value = session
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.GraphDatabase, "driver", lambda *args, **kwargs: driver)

    result = cli.check_database()

    assert result == 0
    driver.session.assert_called_once_with(database="test-db")
    session.run.assert_called_once_with("RETURN 1")
    assert "Connected to Neo4j successfully" in capsys.readouterr().out


def test_check_database_reports_connection_error(monkeypatch, capsys):
    settings = MagicMock(
        neo4j_uri="bolt://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password=SecretStr("test-password"),
        neo4j_database="neo4j",
    )
    driver = MagicMock()
    driver.__enter__.side_effect = RuntimeError("database unavailable password=db-secret api_key=api-secret")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.GraphDatabase, "driver", lambda *args, **kwargs: driver)

    result = cli.check_database()

    assert result == 1
    error = capsys.readouterr().err
    assert "Neo4j connection failed (RuntimeError)" in error
    assert "db-secret" not in error
    assert "api-secret" not in error


def test_check_database_reports_configuration_error(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: (_ for _ in ()).throw(RuntimeError("invalid configuration password=super-secret-api-key")),
    )

    assert cli.check_database() == 1
    error = capsys.readouterr().err
    assert "Configuration error (RuntimeError)" in error
    assert "super-secret-api-key" not in error


def test_init_constraints_uses_configured_database(monkeypatch, capsys):
    settings = MagicMock(
        neo4j_uri="bolt://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password=SecretStr("test-password"),
        neo4j_database="test-db",
    )
    driver = MagicMock()
    session = MagicMock()
    driver.__enter__.return_value = driver
    driver.session.return_value.__enter__.return_value = session
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.GraphDatabase, "driver", lambda *args, **kwargs: driver)
    initialize = MagicMock()
    monkeypatch.setattr(cli, "initialize_constraints", initialize)

    assert cli.init_constraints() == 0
    driver.session.assert_called_once_with(database="test-db")
    initialize.assert_called_once_with(session)
    assert "initialized and verified" in capsys.readouterr().out


def test_init_constraints_reports_database_error(monkeypatch, capsys):
    settings = MagicMock(
        neo4j_uri="bolt://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password=SecretStr("test-password"),
        neo4j_database="neo4j",
    )
    driver = MagicMock()
    driver.__enter__.return_value = driver
    driver.session.return_value.__enter__.return_value = MagicMock()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.GraphDatabase, "driver", lambda *args, **kwargs: driver)
    monkeypatch.setattr(
        cli,
        "initialize_constraints",
        lambda target: (_ for _ in ()).throw(
            RuntimeError("constraint error password=db-secret api_key=api-secret")
        ),
    )

    assert cli.init_constraints() == 1
    error = capsys.readouterr().err
    assert "Neo4j constraint initialization failed (RuntimeError)" in error
    assert "db-secret" not in error
    assert "api-secret" not in error


def test_init_constraints_reports_configuration_error(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: (_ for _ in ()).throw(RuntimeError("invalid configuration password=super-secret-api-key")),
    )

    assert cli.init_constraints() == 1
    error = capsys.readouterr().err
    assert "Configuration error (RuntimeError)" in error
    assert "super-secret-api-key" not in error
