"""Optional dependencies stay outside the default offline environment."""

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
pytest.importorskip("alembic")

from graphrag.persistence.database import PersistenceError, Role, _check, _engine, local_pool
from graphrag.persistence.migrate import head


def test_single_migration_head():
    assert head() == "0001_boundaries"


@pytest.mark.parametrize("account,database,revisions", [
    ("postgres", "graphrag", ["0001_boundaries"]),
    ("graphrag_reader", "other", ["0001_boundaries"]),
    ("graphrag_reader", "graphrag", []),
    ("graphrag_reader", "graphrag", ["unknown"]),
    ("graphrag_reader", "graphrag", ["0001_boundaries", "other"]),
])
def test_refuse_wrong_connection_or_revision(account, database, revisions):
    from unittest.mock import Mock

    connection = Mock()
    result = connection.exec_driver_sql.return_value
    result.one.return_value = (account, database)
    result.scalars.return_value.all.return_value = revisions
    with pytest.raises(PersistenceError, match="Incompatible"):
        _check(connection, Role.READER)


@pytest.mark.parametrize("role,secret", [
    ("graphrag_reader", "secret"), (Role.MIGRATOR, "secret"), (Role.READER, ""),
    (Role.READER, "   "), (Role.READER, "bad\0secret"), (Role.READER, None),
])
def test_invalid_runtime_configuration_fails_before_connect(role, secret):
    with pytest.raises(PersistenceError) as error:
        with local_pool(role, secret):
            pytest.fail("unexpected connection")
    assert "secret" not in str(error.value)


def test_pool_has_fixed_local_target_and_redacts_parameters(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://admin@other/other")
    engine = _engine(Role.READER, "private@:/?#")
    try:
        assert engine.url.host == "postgres" and engine.url.database == "graphrag"
        assert engine.url.username == Role.READER.value
        assert "private" not in repr(engine) and engine.hide_parameters
        assert engine.pool.size() == 2
    finally:
        engine.dispose()


def test_failed_startup_sanitizes_driver_error_and_disposes_pool(monkeypatch):
    from unittest.mock import Mock

    from sqlalchemy.exc import OperationalError

    engine = Mock()
    engine.connect.side_effect = OperationalError("private query", {}, RuntimeError("private diagnostic"))
    monkeypatch.setattr("graphrag.persistence.database._engine", lambda *_: engine)
    with pytest.raises(PersistenceError, match="unavailable") as error:
        with local_pool(Role.READER, "secret"):
            pytest.fail("admitted a broken database")
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    engine.dispose.assert_called_once_with()
