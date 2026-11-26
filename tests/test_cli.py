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
    driver.__enter__.side_effect = RuntimeError("database unavailable")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.GraphDatabase, "driver", lambda *args, **kwargs: driver)

    result = cli.check_database()

    assert result == 1
    assert "database unavailable" in capsys.readouterr().err
