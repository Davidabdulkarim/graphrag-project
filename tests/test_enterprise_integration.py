"""Offline checks for the isolated WP7.7 scenario. Never start Docker from pytest."""

from pathlib import Path
from threading import Event

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import run_persistence_integration
    return run_persistence_integration


def test_separate_reader_has_no_control_inspection_or_provider_credentials():
    overlay = yaml.safe_load((SCRIPTS / "persistence/enterprise.yml").read_text(encoding="utf-8"))
    services = overlay["services"]
    client = services["enterprise"]
    assert client["pull_policy"] == "never"
    assert set(client["environment"]) == {
        "HOME", "CLIENT_PASSWORD", "ALICE_PASSWORD", "GRAPH_A_PASSWORD",
        "GRAPH_B_PASSWORD", "READER_PASSWORD", "AUDIT_WRITER_PASSWORD",
    }
    assert set(client["networks"]) == {"sealed", "login", "login-audit"}
    assert overlay["networks"]["sealed"]["internal"]
    for service in ("graph-a", "graph-b"):
        assert set(services[service]["networks"]) == {"default", "sealed"}
    assert not {"ports", "volumes", "privileged", "network_mode", "env_file"} & client.keys()


@pytest.mark.parametrize("failure", [None, "before", "after"])
def test_switch_only_after_read_and_cleanup_on_refusal(runner, failure):
    publisher = ("publisher",)
    ready, resumed = Event(), Event()
    calls = []

    def compose(*cmd):
        calls.append(cmd)
        if cmd[-1] == "check_enterprise.py":
            ready.set()
            if failure == "before":
                raise runner.RunnerError("client failure")
            assert resumed.wait(3)
        elif cmd[-2:] == ("check_login.py", "wait"):
            assert ready.wait(3)
            if failure == "before":
                raise runner.RunnerError("wait failure")
        elif cmd == ("publisher", "resume", "publish"):
            assert ready.is_set()
        elif cmd == ("publisher", "wait", "replace"):
            if failure == "after":
                raise runner.RunnerError("publisher failure")
        elif cmd[-1] in ("resume", "abort"):
            resumed.set()

    if failure:
        with pytest.raises(runner.RunnerError, match="client failure" if failure == "before" else "publisher failure"):
            runner.check_enterprise(compose, publisher)
        assert not any(cmd[0] == "run" for cmd in calls)
        if failure == "after":
            assert ("publisher", "resume", "publish") in calls
            assert calls[-1][-1] == "abort"
        else:
            assert ("publisher", "resume", "publish") not in calls
            assert not resumed.is_set()
    else:
        runner.check_enterprise(compose, publisher)
        assert [cmd[1:] for cmd in calls if cmd[0] == "publisher"] == [
            ("wait", "publish"), ("resume", "publish"), ("wait", "replace"),
        ]
        assert calls[-2][-1] == "resume" and calls[-1][-1].endswith("check_enterprise_events()")


def test_enterprise_flag_implies_both_scenarios_and_preserves_local_builder(runner, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "_local_context", lambda _: "local")
    monkeypatch.setattr(runner, "_run_project", lambda env, context, *modes:
                        calls.append((context, env["BUILDX_BUILDER"], *modes)))
    runner.run(False, enterprise=True)
    runner.run(True, governance=True)
    assert calls == [("local", "local", True, True, True), ("local", "local", True, True, False)]
