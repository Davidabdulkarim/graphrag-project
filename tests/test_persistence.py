"""Optional dependencies stay outside the default offline environment."""

import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
pytest.importorskip("alembic")

from graphrag.persistence.database import PersistenceError, Role, _check, _engine, local_pool
from graphrag.persistence.migrate import head


def test_single_migration_head():
    assert head() == "0005_activity"


@pytest.mark.parametrize("account,database,revisions", [
    ("postgres", "graphrag", [head()]),
    ("graphrag_reader", "other", [head()]),
    ("graphrag_reader", "graphrag", []),
    ("graphrag_reader", "graphrag", ["unknown"]),
    ("graphrag_reader", "graphrag", [head(), "other"]),
])
def test_refuse_wrong_connection_or_revision(account, database, revisions):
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


@pytest.mark.parametrize("account,database,state,accepted", [
    ("graphrag_reader", "graphrag", "42501", True),
    ("graphrag_reader", "graphrag", "42P01", True),
    ("graphrag_reader", "graphrag", "3F000", True),
    ("postgres", "graphrag", "42501", False),
    ("graphrag_reader", "other", "42501", False),
    ("graphrag_reader", "graphrag", "08006", False),
    ("graphrag_reader", "graphrag", "42601", False),
    ("graphrag_reader", "graphrag", "login", False),
    ("graphrag_reader", "graphrag", "identity", False),
    ("graphrag_reader", "graphrag", "wrong_revision", False),
])
def test_unmigrated_probe_requires_schema_refusal(monkeypatch, account, database, state, accepted):
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from scripts.persistence import probe

    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    identity = Mock()
    identity.one.return_value = (account, database)
    if state == "login":
        engine.connect.side_effect = OperationalError(None, None, Exception("private"))
    elif state == "identity":
        connection.exec_driver_sql.side_effect = ProgrammingError(None, None, Mock(sqlstate="42501"))
    elif state == "wrong_revision":
        version = Mock()
        version.scalars.return_value.all.return_value = ["other"]
        connection.exec_driver_sql.side_effect = [identity, version]
    else:
        failure = ProgrammingError(None, None, Mock(sqlstate=state))
        connection.exec_driver_sql.side_effect = [identity, failure]
    monkeypatch.setattr("graphrag.persistence.database._engine", lambda *_: engine)
    if accepted:
        probe.verify_unmigrated(Role.READER, "secret")
    else:
        with pytest.raises(PersistenceError):
            probe.verify_unmigrated(Role.READER, "secret")
    engine.dispose.assert_called_once_with()


def test_unmigrated_probe_rejects_successful_admission(monkeypatch):
    from scripts.persistence import probe

    monkeypatch.setattr(probe, "local_pool", MagicMock())
    monkeypatch.setattr(sys, "argv", ["probe.py", "unmigrated"])
    monkeypatch.setenv("PUBLISHER_PASSWORD", "secret")
    with pytest.raises(AssertionError, match="admitted an unmigrated database"):
        probe.verify()


def test_runtime_probe_rejects_extra_revision_grant_despite_denied_update(monkeypatch):
    from sqlalchemy.exc import ProgrammingError

    from scripts.persistence import probe

    pool, connection = Mock(), Mock()
    pool.connect.return_value = nullcontext(connection)

    def execute(statement):
        if statement.startswith("SELECT has_table_privilege"):
            result = Mock()
            result.scalar_one.return_value = True
            return result
        raise ProgrammingError(None, None, Mock(sqlstate="42501"))

    connection.exec_driver_sql.side_effect = execute
    monkeypatch.setattr(probe, "local_pool", lambda *_: nullcontext(pool))
    monkeypatch.setattr(sys, "argv", ["probe.py"])
    monkeypatch.setenv("PUBLISHER_PASSWORD", "secret")
    with pytest.raises(AssertionError, match="unexpected revision table privilege"):
        probe.verify()


def test_repeated_upgrade_requires_successful_probe(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_persistence_integration as runner

    steps = []

    def docker(args, env, **kwargs):
        if "run" in args:
            steps.append("baseline" if "-c" in args else args[-1])
            if steps.count("probe") == 3:
                raise runner.RunnerError("final probe failed")
        if "down" in args:
            steps.append("down")
        return Mock(stdout="")

    monkeypatch.setattr(runner, "_local_context", lambda env: "local")
    monkeypatch.setattr(runner, "_docker", docker)
    with pytest.raises(runner.RunnerError, match="final probe failed"):
        runner.run(False)
    assert steps == ["unmigrated", "baseline", "check_controller.py", "baseline", "migrate",
                     "probe", "probe", "migrate", "probe", "down"]
    assert "integration passed" not in capsys.readouterr().out
