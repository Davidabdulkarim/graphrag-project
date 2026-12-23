"""WP7.4 test-only adapter. No Docker or external authentication needed."""

from unittest.mock import Mock

import pytest

from graphrag.publication import PublicationError
from scripts.persistence.graph_target import CommunityTarget, _Reader, _Writer, store_id


def transaction(identifier, name="neo4j"):
    tx = Mock()
    tx.run.return_value.single.return_value = {"id": identifier, "name": name}
    return tx


@pytest.mark.parametrize("value,name", [
    ("", "neo4j"), ("a" * 64, "system"), ("z" * 64, "neo4j"), (None, "neo4j"),
])
def test_store_requires_exact_database_and_valid_id(value, name):
    with pytest.raises(PublicationError):
        store_id(transaction(value, name))


@pytest.mark.parametrize("adapter,method", [(_Reader, "execute_read"), (_Writer, "execute_write")])
def test_retry_cannot_use_another_store(adapter, method):
    session = Mock()
    first = transaction("A" * 64)
    replacement = transaction("B" * 64)
    calls = []

    def operation(tx, key):
        calls.append((tx, key))
        return 42

    operation.timeout = 5

    def retry(fn, *args):
        assert fn.timeout == 5
        assert fn(first, *args) == 42
        return fn(replacement, *args)

    getattr(session, method).side_effect = retry
    with pytest.raises(PublicationError):
        getattr(adapter(session, "A" * 64), method)(operation, "sample")
    assert calls == [(first, "sample")]


def test_only_fixed_targets_and_no_writer_on_reader():
    with pytest.raises(PublicationError):
        CommunityTarget("bolt://other:7687", "test", None)
    assert not hasattr(_Reader(None, "A" * 64), "execute_write")


def test_governance_runner_confines_host_transitions(monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_persistence_integration as runner

    changes = []
    env = {"GRAPH_A_READ_ONLY": "false", "GRAPH_B_READ_ONLY": "false",
           "GRAPH_B_VOLUME": "graph-b-data"}

    def compose(*args):
        if "--force-recreate" in args:
            assert "--no-deps" in args
            changes.append((args[-1], *env.values()))

    runner.check_graphs(compose, env)
    assert changes == [
        ("graph-a", "true", "false", "graph-b-data"),
        ("graph-b", "true", "true", "graph-b-data"),
        ("graph-b", "true", "false", "replacement-data"),
        ("graph-b", "true", "true", "replacement-data"),
    ]


def test_worker_failure_is_never_success(monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_persistence_integration as runner

    def compose(*args):
        if args[-1] == "check_graphs.py":
            raise runner.RunnerError("graph verification failed")
        if "wait" in args:
            raise runner.RunnerError("worker stopped")

    with pytest.raises(runner.RunnerError, match="graph verification failed"):
        runner.check_graphs(compose, {})


def test_replacement_failure_cleans_both_volume_configurations(monkeypatch, capsys):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_persistence_integration as runner

    cleanup = []

    def docker(args, env, **kwargs):
        if "down" in args:
            assert kwargs["cleanup"] and "--volumes" in args
            cleanup.append(env["GRAPH_B_VOLUME"])
        return Mock(stdout="")

    def fail(compose, env, *, enterprise):
        assert not enterprise
        env["GRAPH_B_VOLUME"] = "replacement-data"
        raise runner.RunnerError("replacement unavailable")

    monkeypatch.setattr(runner, "_local_context", lambda env: "local")
    monkeypatch.setattr(runner, "_docker", docker)
    monkeypatch.setattr(runner, "check_graphs", fail)
    with pytest.raises(runner.RunnerError, match="replacement unavailable"):
        runner.run(False, governance=True)
    assert cleanup == ["replacement-data", "graph-b-data"]
    assert "passed" not in capsys.readouterr().out
