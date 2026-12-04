from contextlib import suppress
from concurrent.futures import ThreadPoolExecutor
from importlib.util import module_from_spec, spec_from_file_location
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
import yaml


_PATH = Path(__file__).resolve().parents[1] / "scripts" / "run_neo4j_integration.py"
_SPEC = spec_from_file_location(_PATH.stem, _PATH)
assert _SPEC is not None and _SPEC.loader is not None
runner = module_from_spec(_SPEC)
_SPEC.loader.exec_module(runner)


@pytest.fixture
def verify(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    target = tmp_path / f"test_{tmp_path.name}.py"

    def run(source, *filters, missing=False):
        target.write_text("import pytest\n" + source, encoding="utf-8")
        options = [
            str(tmp_path), "-c", str(runner.ROOT / "pyproject.toml"),
            "--rootdir", str(tmp_path), "--confcutdir", str(tmp_path),
            "--import-mode=importlib", "--strict-markers", "-o", "addopts=",
            "-p", "no:cacheprovider", "-m", "neo4j_live", *filters,
        ]
        required = (target, tmp_path / "test_absent.py") if missing else (target,)
        return runner._verify_pytest(options, required)

    return run


@pytest.mark.parametrize("keyword", [None, "", " \t", "test_live", "no_match"])
def test_coverage_uses_effective_keyword(verify, keyword):
    filters = ["-k", keyword] if keyword is not None else []
    status = verify("@pytest.mark.neo4j_live\ndef test_live(): pass\n", *filters, missing=True)
    assert status == {None: 1, "": 1, " \t": 1, "test_live": 0, "no_match": 5}[keyword]


@pytest.mark.parametrize("source", [
    "@pytest.mark.neo4j_live\ndef test_live(): pytest.skip('unexpected')\n",
    "@pytest.mark.neo4j_live\ndef test_live(): pytest.exit('early', returncode=0)\n",
    "@pytest.mark.neo4j_live\ndef test_live(): pass\n"
    "@pytest.mark.neo4j_live\ndef test_later(): pytest.exit('early', returncode=0)\n",
    "@pytest.fixture\ndef resource():\n    yield\n    pytest.exit('early teardown', returncode=0)\n"
    "@pytest.mark.neo4j_live\ndef test_live(resource): pass\n",
])
def test_verification_requires_a_complete_passing_run(verify, source):
    assert verify(source) == 1


def test_collection_checks_markers_before_keyword_filtering(verify):
    assert verify(
        "@pytest.mark.neo4j_live\ndef test_live(): pass\ndef test_unmarked(): pass\n", "-k", "test_live",
    ) == pytest.ExitCode.USAGE_ERROR


def test_success_deselects_offline_tests_and_requires_a_passing_teardown(verify, capsys):
    assert verify(
        "@pytest.fixture\ndef resource():\n    yield\n"
        "@pytest.mark.neo4j_live\ndef test_live(resource): pass\n"
        "@pytest.mark.neo4j_offline\ndef test_offline(): pytest.fail('must be deselected')\n",
    ) == 0
    assert "Verified 1 passing live Neo4j tests." in capsys.readouterr().out


@pytest.mark.parametrize("argv, retrieval, unconstrained, profile", [
    ([], False, False, False),
    (["--retrieval"], True, False, False),
    (["--mode", "unconstrained"], True, True, False),
    (["--mode", "unconstrained", "--profile"], True, True, True),
])
def test_options_select_the_expected_live_suite(argv, retrieval, unconstrained, profile):
    options, required = runner._pytest_options(runner._arguments([*argv, "-k", "entity_resolution"]))
    assert options[0] == (runner.RETRIEVAL if retrieval else runner.INTEGRATION).as_posix()
    assert required == ((runner.RETRIEVAL,) if retrieval else runner.FULL_LIVE_MODULES)
    assert options[options.index("-m") + 1] == (
        "neo4j_live and neo4j_unconstrained" if unconstrained else "neo4j_live and not neo4j_unconstrained"
    )
    assert options[options.index("-k") + 1] == "entity_resolution"
    assert ("-s" in options) == profile


@pytest.fixture
def docker(monkeypatch):
    state = SimpleNamespace(
        docker_calls=[], cleanup_flags=[], owned=None, leftover=None, pytest_status=0,
        wait_failure=None, startup_failure=None, startup_command="run", cleanup_failure=False,
        cleanup_signal=None, log_failure=None, image=False, image_stuck=False, delays=[],
        signal_on=None, buildx_configs=set(), log_stdout="test output with test-password\n", log_stderr="",
    )
    test_id = "a" * 64
    project = "graphrag-neo4j-run-id"
    image = f"{project}-tests:latest"
    def local_context(env):
        assert not any(key.upper().startswith("BUILDX_") for key in env)
        assert not any(key.upper() == "DOCKER_BUILDKIT" for key in env)
        return "local"

    monkeypatch.setattr(runner, "_local_context", local_context)
    monkeypatch.setattr(runner.secrets, "token_hex", lambda size: {16: "run-id", 24: "test-password"}[size])
    monkeypatch.setenv("NEO4J_PASSWORD", "application-password")
    monkeypatch.setenv("OPENAI_API_KEY", "application-key")
    monkeypatch.setenv("COMPOSE_FILE", "development.yml")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setattr(runner, "time", SimpleNamespace(sleep=state.delays.append))

    def execute(args, env, *, context, timeout, operation=None, cleanup=False):
        assert context == "local"
        assert env["GRAPHRAG_TEST_NEO4J_PASSWORD"] == "test-password"
        assert env["COMPOSE_DISABLE_ENV_FILE"] == "1"
        assert env["DOCKER_BUILDKIT"] == "1"
        assert env["COMPOSE_BAKE"] == "false"
        assert env["BUILDX_BUILDER"] == context
        assert set(key for key in env if key.upper().startswith("BUILDX_")) == {"BUILDX_BUILDER", "BUILDX_CONFIG"}
        buildx_config = Path(env["BUILDX_CONFIG"])
        assert buildx_config.is_dir()
        if not state.docker_calls:
            assert list(buildx_config.iterdir()) == []
        state.buildx_configs.add(buildx_config)
        assert not {"NEO4J_PASSWORD", "OPENAI_API_KEY", "COMPOSE_FILE", "PYTEST_ADDOPTS"} & env.keys()
        state.docker_calls.append(tuple(args))
        state.cleanup_flags.append(cleanup)
        output = ""
        diagnostic = ""
        if state.signal_on == tuple(args[:2] if args[0] != "compose" else [args[0], args[5]]):
            signal.raise_signal(signal.SIGTERM)
        if args[0] == "compose":
            assert args[1:5] == ["--file", str(runner.COMPOSE_FILE), "--project-name", project]
            command = args[5]
            assert operation == f"docker compose {command}"
            if command == "pull":
                assert args[6:] == ["--policy", "missing", "neo4j"]
                assert timeout == 300
            elif command == "build":
                assert args[6:] == ["--builder", context, "tests"]
                assert timeout == 300
            elif command == "up":
                assert args[6:] == ["--detach", "--wait", "--pull", "never", "neo4j"]
                assert timeout == 90
            elif command == "run":
                assert args[6:13] == [
                    "--detach", "--no-deps", "-T", "--interactive=false", "--name", f"{project}-tests", "tests",
                ]
                state.owned = test_id
                output = test_id
            elif command == "down":
                assert state.owned is None
                assert args[6:8] == ["--timeout", str(runner.STOP_GRACE)]
                assert timeout == runner.CLEANUP_TIMEOUT > runner.STOP_GRACE
                if state.cleanup_failure:
                    raise runner.RunnerError("Docker failed to remove the project.")
            if command == state.startup_command and state.startup_failure:
                raise state.startup_failure
        elif args[:2] == ["container", "wait"]:
            assert args[-1] == test_id
            assert timeout == runner.TEST_TIMEOUT
            if state.wait_failure:
                raise state.wait_failure
            output = str(state.pytest_status)
        elif args[:2] == ["container", "logs"]:
            assert args[-1] == test_id
            if state.log_failure:
                raise state.log_failure
            output = state.log_stdout
            diagnostic = state.log_stderr
        elif args[:2] == ["container", "rm"]:
            assert args[-1] == state.owned
            assert timeout == runner.CLEANUP_TIMEOUT
            if state.cleanup_signal:
                signal.raise_signal(state.cleanup_signal)
            state.owned = None
        elif args[:2] == ["image", "ls"]:
            assert args == ["image", "ls", "--quiet", "--filter", f"reference={image}"]
            output = "test-image-id" if state.image else ""
        elif args[:2] == ["image", "rm"]:
            assert args == ["image", "rm", image]
            assert timeout == runner.CLEANUP_TIMEOUT
            if not state.image_stuck:
                state.image = False
        elif args[1] == "ls":
            assert f"label=com.docker.compose.project={project}" in args
            if "label=com.docker.compose.service=tests" in args:
                output = state.owned or ""
            elif args[0] == state.leftover:
                output = "still-present"
        else:
            pytest.fail(f"Unexpected Docker operation {args}")
        return subprocess.CompletedProcess(args, 0, stdout=output, stderr=diagnostic)

    monkeypatch.setattr(runner, "_docker", execute)
    return state


@pytest.mark.parametrize("endpoint", ["ssh://remote", "tcp://127.0.0.1:2376"])
def test_refuses_remote_docker_contexts(monkeypatch, endpoint):
    results = iter(("remote", endpoint))
    monkeypatch.setattr(runner, "_docker", lambda *args, **kwargs: SimpleNamespace(stdout=next(results)))
    with pytest.raises(runner.RunnerError, match="Use a local Docker context"):
        runner._local_context({})


@pytest.mark.parametrize("server, error", [
    ("linux 1.44", None), ("linux 1.51", None), ("linux 2.0", None),
    ("linux 1.43", "Engine 25"), ("linux invalid", "Engine 25"),
    ("linux", "Engine 25"), ("windows 1.51", "Linux containers"),
])
def test_engine_compatibility_is_checked_before_compose(monkeypatch, server, error):
    results = iter(("local", "unix:///var/run/docker.sock", server))

    def metadata(args, env, **kwargs):
        assert args[0] in {"context", "version"}
        if args[0] == "version":
            assert kwargs["context"] == "local"
            assert args[-1] == "{{.Server.Os}} {{.Server.APIVersion}}"
        return SimpleNamespace(stdout=next(results))

    monkeypatch.setattr(runner, "_docker", metadata)
    if error is None:
        assert runner._local_context({}) == "local"
    else:
        with pytest.raises(runner.RunnerError, match=error):
            runner._local_context({})


def test_build_ignores_external_build_settings(docker, monkeypatch, tmp_path):
    overrides = {
        "BUILDX_BUILDER": "remote", "buildx_config": str(tmp_path),
        "docker_buildkit": "0", "COMPOSE_BAKE": "true", "BUILDX_GIT_INFO": "false",
    }
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    docker.startup_command = "build"
    docker.startup_failure = runner.RunnerError("BuildKit unavailable")
    assert runner.main([]) == 1
    assert [args[5] for args in docker.docker_calls if args[0] == "compose"] == ["pull", "build", "down"]
    assert len(docker.buildx_configs) == 1
    config = docker.buildx_configs.pop()
    assert config != tmp_path and not config.exists()
    assert {key: os.environ[key] for key in overrides} == overrides


def test_cleanup_refuses_a_replacement_test_container(monkeypatch):
    run = runner.ComposeRun("local", {})
    monkeypatch.setattr(run, "test_containers", lambda: ["b" * 64])
    monkeypatch.setattr(run, "docker", lambda *args: pytest.fail("must not remove the replacement"))
    monkeypatch.setattr(run, "compose", lambda *args: pytest.fail("must not stop its database"))
    with pytest.raises(runner.RunnerError, match="container ID changed"):
        run.cleanup("a" * 64)


@pytest.mark.parametrize("status", [0, 3, 5])
def test_container_exit_and_cleanup_are_authoritative(docker, capsys, status):
    docker.pytest_status = status
    assert runner.main(["--mode", "unconstrained", "-k", "entity_resolution"]) == status
    commands = docker.docker_calls
    assert [args[5] for args in commands if args[0] == "compose"] == ["pull", "build", "up", "run", "down"]
    logs = next(i for i, args in enumerate(commands) if args[:2] == ("container", "logs"))
    assert not any(docker.cleanup_flags[:logs + 1])
    assert all(docker.cleanup_flags[logs + 1:])
    assert next(args for args in commands if args[0] == "compose" and args[5] == "run")[13:] == (
        "--mode", "unconstrained", "-k", "entity_resolution",
    )
    assert next(i for i, args in enumerate(commands) if args[:2] == ("container", "rm")) < next(
        i for i, args in enumerate(commands) if args[0] == "compose" and args[5] == "down"
    )
    assert [args[0] for args in commands[-3:]] == ["container", "network", "volume"]
    output = capsys.readouterr().out
    assert "test output with [redacted]" in output
    assert "test-password" not in output
    assert ("verification and cleanup succeeded" in output) == (status == 0)


@pytest.mark.parametrize("failure, status", [(KeyboardInterrupt(), 130), (runner.RunnerTimeout("test deadline"), 124)])
def test_cancellation_finishes_cleanup_after_another_interrupt(docker, failure, status):
    docker.wait_failure = failure
    docker.cleanup_signal = signal.SIGINT
    assert runner.main([]) == status
    assert docker.owned is None
    assert any(args[0] == "compose" and args[5] == "down" for args in docker.docker_calls)


@pytest.mark.parametrize("failure, status", [
    (runner.RunnerError("registry access denied"), 1), (runner.RunnerTimeout("pull deadline"), 124),
    (KeyboardInterrupt(), 130),
])
def test_failed_pull_creates_no_project(docker, failure, status):
    docker.startup_command = "pull"
    docker.startup_failure = failure
    assert runner.main([]) == status
    assert [args[5] for args in docker.docker_calls] == ["pull"]


def test_missing_image_at_startup_cleans_up_without_retry(docker):
    docker.startup_command = "up"
    docker.startup_failure = runner.RunnerError("image missing")
    assert runner.main([]) == 1
    assert [args[5] for args in docker.docker_calls if args[0] == "compose"] == ["pull", "build", "up", "down"]


def test_interrupt_after_passing_tests_finishes_cleanup(docker):
    docker.cleanup_signal = signal.SIGINT
    assert runner.main([]) == 130
    assert [args[0] for args in docker.docker_calls[-3:]] == ["container", "network", "volume"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX SIGTERM cancellation")
@pytest.mark.parametrize("operation, pytest_status, expected, sweep_count", [
    (("container", "wait"), 0, 143, 1),
    (("compose", "run"), 0, 143, 2),
    (("container", "logs"), 5, 5, 1),
    (None, 0, 143, 1),
])
def test_sigterm_finishes_cleanup(docker, operation, pytest_status, expected, sweep_count):
    docker.signal_on = operation
    docker.pytest_status = pytest_status
    docker.cleanup_signal = signal.SIGTERM

    def unexpected_sigterm(signum, frame):
        pytest.fail("SIGTERM reached pytest's handler during the project lifecycle")

    original_sigterm = signal.signal(signal.SIGTERM, unexpected_sigterm)
    original_sigint = signal.getsignal(signal.SIGINT)
    try:
        assert runner.main([]) == expected
        assert signal.getsignal(signal.SIGTERM) is unexpected_sigterm
        assert signal.getsignal(signal.SIGINT) is original_sigint
    finally:
        signal.signal(signal.SIGTERM, original_sigterm)
        signal.signal(signal.SIGINT, original_sigint)
    assert docker.owned is None
    commands = docker.docker_calls
    down = [i for i, args in enumerate(commands) if args[0] == "compose" and args[5] == "down"]
    assert len(down) == sweep_count
    assert docker.delays == [runner.RECONCILE_DELAY] * (sweep_count - 1)
    if operation != ("compose", "run"):
        assert next(i for i, args in enumerate(commands) if args[:2] == ("container", "rm")) < down[0]
    assert [args[0] for args in commands[-3:]] == ["container", "network", "volume"]


@pytest.mark.parametrize("encoding, visible", [("cp1252", r"\U0001f642"), ("utf-8", "\U0001f642")])
def test_log_encoding_preserves_status_and_cleanup(docker, monkeypatch, encoding, visible):
    docker.pytest_status = 5
    docker.log_stdout = docker.log_stderr = "résultat \U0001f642 test-password\n"
    with (
        io.TextIOWrapper(io.BytesIO(), encoding=encoding, newline="", write_through=True) as stdout,
        io.TextIOWrapper(io.BytesIO(), encoding=encoding, newline="", write_through=True) as stderr,
        monkeypatch.context() as patch,
    ):
        patch.setattr(sys, "stdout", stdout)
        patch.setattr(sys, "stderr", stderr)
        assert runner.main([]) == 5
        assert stdout.buffer.getvalue().decode(encoding).endswith(f"résultat {visible} [redacted]\n")
        assert stderr.buffer.getvalue().decode(encoding) == f"résultat {visible} [redacted]\n"
    assert docker.owned is None
    assert [args[0] for args in docker.docker_calls[-3:]] == ["container", "network", "volume"]


def test_docker_failure_can_be_reported_on_legacy_stderr(docker, monkeypatch):
    docker.startup_failure = runner.RunnerError("image build failed \U0001f642")
    docker.startup_command = "build"
    with (
        io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="", write_through=True) as stderr,
        monkeypatch.context() as patch,
    ):
        patch.setattr(sys, "stderr", stderr)
        assert runner.main([]) == 1
        assert stderr.buffer.getvalue() == b"image build failed \\U0001f642\n"
    assert [args[0] for args in docker.docker_calls[-3:]] == ["container", "network", "volume"]


def _exercise_cleanup_interrupt(directory):
    """Runs in a private console/session so the broadcast cannot interrupt pytest."""
    ready = directory / "ready"
    release = directory / "release"
    helper = """
import sys, time
from pathlib import Path
ready, release = map(Path, sys.argv[1:])
ready.touch()
while not release.exists():
    time.sleep(0.01)
print("finished")
"""
    received = []
    if os.name == "nt":
        import ctypes

        # CI launchers can pass down the console's ignore-Ctrl+C attribute.
        assert ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    signal.signal(signal.SIGINT, lambda *_: received.append(True))
    launch = subprocess.run

    def fake_docker(command, **kwargs):
        return launch([sys._base_executable, "-c", helper, str(ready), str(release)], **kwargs)

    subprocess.run = fake_docker
    with ThreadPoolExecutor(max_workers=1) as pool:
        child = pool.submit(runner._docker, ["volume", "ls"], dict(os.environ), timeout=10, cleanup=True)
        deadline = time.monotonic() + 8
        try:
            while not ready.exists():
                assert not child.done() and time.monotonic() < deadline
                time.sleep(0.01)
            if os.name == "nt":
                assert ctypes.windll.kernel32.GenerateConsoleCtrlEvent(0, 0)
            else:
                os.killpg(os.getpgrp(), signal.SIGINT)
            while not received:
                assert time.monotonic() < deadline
                time.sleep(0.01)
        finally:
            release.touch()
        assert child.result().stdout.strip() == "finished"


def test_terminal_interrupt_reaches_runner_and_cleanup_child_finishes(tmp_path):
    options = {}
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        options.update(creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup)
    else:
        options["start_new_session"] = True
    harness = (
        "import runpy, sys\nfrom pathlib import Path\n"
        "runpy.run_path(sys.argv[1])['_exercise_cleanup_interrupt'](Path(sys.argv[2]))"
    )
    # Start the interpreter directly so a Windows venv launcher cannot receive the broadcast.
    result = subprocess.run(
        [sys._base_executable, "-c", harness, __file__, str(tmp_path)], timeout=20, capture_output=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, text=True, **options,
    )
    assert result.returncode == 0, result.stderr


def test_interrupted_startup_recovers_the_test_container_by_project(docker, capsys):
    docker.startup_failure = KeyboardInterrupt()
    assert runner.main([]) == 130
    assert docker.owned is None
    assert docker.delays == [2]
    start = next(i for i, args in enumerate(docker.docker_calls) if args[0] == "compose" and args[5] == "run")
    assert all(docker.cleanup_flags[start + 1:])
    assert "Check graphrag-neo4j-run-id" in capsys.readouterr().err


@pytest.mark.parametrize("stuck", [False, True])
def test_interrupted_build_reconciles_exact_image_tag_and_reports_leftovers(docker, monkeypatch, capsys, stuck):
    docker.startup_command = "build"
    docker.startup_failure = runner.RunnerTimeout("build deadline")
    docker.image_stuck = stuck

    def finish_build_after_first_sweep(delay):
        assert any(args[0] == "compose" and args[5] == "down" for args in docker.docker_calls)
        docker.delays.append(delay)
        docker.image = True

    monkeypatch.setattr(runner.time, "sleep", finish_build_after_first_sweep)
    assert runner.main([]) == 124

    assert docker.delays == [2]
    assert sum(args[0] == "compose" and args[5] == "down" for args in docker.docker_calls) == 2
    tag = "graphrag-neo4j-run-id-tests:latest"
    assert [args[2] for args in docker.docker_calls if args[:2] == ("image", "rm")] == [tag]
    assert docker.image == stuck
    error = capsys.readouterr().err
    assert ("Could not verify cleanup" in error) == stuck
    assert "graphrag-neo4j-run-id in Docker context local" in error
    assert tag in error


def test_second_sweep_removes_late_test_container_even_if_first_sweep_failed(docker, monkeypatch, capsys):
    docker.startup_command = "up"
    docker.startup_failure = KeyboardInterrupt()
    docker.cleanup_failure = True

    def finish_startup_after_first_sweep(delay):
        docker.delays.append(delay)
        docker.cleanup_failure = False
        docker.owned = "a" * 64

    monkeypatch.setattr(runner.time, "sleep", finish_startup_after_first_sweep)
    assert runner.main([]) == 130
    assert docker.delays == [2]
    assert docker.owned is None
    assert sum(args[0] == "compose" and args[5] == "down" for args in docker.docker_calls) == 2
    assert "Could not verify cleanup" not in capsys.readouterr().err


def test_test_service_overrides_only_its_logging_driver():
    services = yaml.safe_load(runner.COMPOSE_FILE.read_text(encoding="utf-8"))["services"]
    assert services["tests"]["logging"]["driver"] == "local"
    assert "logging" not in services["neo4j"]


def test_neo4j_healthcheck_uses_fast_probes_only_during_startup():
    healthcheck = yaml.safe_load(runner.COMPOSE_FILE.read_text(encoding="utf-8"))["services"]["neo4j"]["healthcheck"]
    assert (healthcheck["start_period"], healthcheck["start_interval"], healthcheck["interval"]) == ("90s", "2s", "5m")
    assert healthcheck["timeout"] == "5s"
    assert healthcheck["retries"] == 3
    assert "cypher-shell" in healthcheck["test"][1]
    assert '-p "$${NEO4J_AUTH#*/}"' in healthcheck["test"][1]


@pytest.mark.skipif(os.name != "nt", reason="reproduces Windows waiting for inherited Docker output handles")
def test_windows_compose_timeout_reaches_cleanup_with_descendant_still_alive(tmp_path, monkeypatch, capsys):
    import _winapi

    ready = tmp_path / "descendant"
    source = """
from pathlib import Path
import subprocess
import sys

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(10)"], close_fds=False,
)
ready = Path(sys.argv[1])
marker = ready.with_suffix(".tmp")
marker.write_text(str(child.pid), encoding="ascii")
marker.replace(ready)
child.wait()
"""
    popen = subprocess.Popen
    descendant = None
    cleaned = []
    started = None

    def launch(args, **kwargs):
        nonlocal descendant, started
        assert args[3:5] == ["compose", "--file"]
        if "pull" in args:
            return popen([sys._base_executable, "-c", "pass"], **kwargs)
        parent = popen([sys._base_executable, "-c", source, str(ready)], **kwargs)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists():
                assert parent.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.01)
            pid = int(ready.read_text(encoding="ascii"))
            descendant = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 0x0001, False, pid)  # PROCESS_TERMINATE
            started = time.monotonic()
            return parent
        except BaseException:
            parent.kill()
            parent.wait(timeout=5)
            raise

    def cleanup(run, test_id):
        assert test_id is None
        assert descendant is not None
        assert _winapi.WaitForSingleObject(descendant, 0) == _winapi.WAIT_TIMEOUT
        cleaned.append(time.monotonic() - started)

    monkeypatch.setattr(subprocess, "Popen", launch)
    original_compose = runner.ComposeRun.compose

    def compose(run, *args, timeout):
        return original_compose(run, *args, timeout=0.25 if args[0] == "build" else timeout)

    monkeypatch.setattr(runner.ComposeRun, "compose", compose)
    delays = []
    monkeypatch.setattr(runner, "time", SimpleNamespace(sleep=delays.append))
    monkeypatch.setattr(runner, "_local_context", lambda env: "local")
    monkeypatch.setattr(runner.ComposeRun, "cleanup", cleanup)
    try:
        assert runner.main([]) == 124
        assert len(cleaned) == 2 and max(cleaned) < 3
        assert delays == [2]
        assert "docker compose build exceeded 0.25 seconds." in capsys.readouterr().err
    finally:
        if descendant is not None:
            try:
                if _winapi.WaitForSingleObject(descendant, 0) == _winapi.WAIT_TIMEOUT:
                    with suppress(PermissionError):
                        _winapi.TerminateProcess(descendant, 1)
                    _winapi.WaitForSingleObject(descendant, 5000)
            finally:
                _winapi.CloseHandle(descendant)


@pytest.mark.parametrize("command, detail", [
    ("pull", "registry access denied"),
    ("build", "pip found no matching distribution"),
    ("up", "Neo4j container is unhealthy"),
])
def test_compose_failure_reports_bounded_redacted_diagnostics(monkeypatch, command, detail):
    password = "secret-start-secret-end"
    limit = runner.DIAGNOSTIC_LIMIT

    def fail(args, *, stdout, stderr, **kwargs):
        stdout.write("old build output\n" + "x" * limit + f"Latest output with {password}\n")
        # A tail taken before redaction would include the final characters of the password.
        stderr.write("old error\n" + password + "y" * (limit - len(detail) - 6) + "\n" + detail)
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(subprocess, "run", fail)
    run = runner.ComposeRun("local", {"GRAPHRAG_TEST_NEO4J_PASSWORD": password})
    with pytest.raises(runner.RunnerError) as raised:
        run.compose(command, "tests" if command == "build" else "neo4j")

    summary, output = str(raised.value).split("\n", 1)
    assert summary == f"docker compose {command} exited with status 1."
    assert "Latest output with [redacted]" in output
    assert detail in output
    assert len(output) <= 2 * limit + 1
    assert "old build output" not in output and "old error" not in output
    assert password not in output and password[-5:] not in output


def test_unverified_cleanup_cannot_report_success(docker, capsys):
    docker.leftover = "volume"
    assert runner.main([]) == 1
    captured = capsys.readouterr()
    assert "Could not verify cleanup for graphrag-neo4j-run-id" in captured.err
    assert "verification and cleanup succeeded" not in captured.out


@pytest.mark.parametrize("failure", [runner.RunnerTimeout("logging timed out"), KeyboardInterrupt()])
def test_diagnostics_and_cleanup_failures_preserve_a_nonzero_test_status(docker, failure):
    docker.pytest_status = 1
    docker.log_failure = failure
    docker.cleanup_failure = True
    assert runner.main([]) == 1
