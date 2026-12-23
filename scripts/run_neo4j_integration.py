"""Run the marked Neo4j integration tests in a disposable local Compose project."""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = Path(__file__).with_name("neo4j.integration.compose.yml").resolve()
INTEGRATION = Path("tests/integration")
RETRIEVAL = INTEGRATION / "test_graph_retriever_neo4j.py"
FULL_LIVE_MODULES = (
    RETRIEVAL,
    INTEGRATION / "test_import_synthetic_cli_neo4j.py",
    INTEGRATION / "test_node_ingestion_neo4j.py",
    INTEGRATION / "test_relationship_ingestion_neo4j.py",
)
DOCKER_TIMEOUT = 10
CLEANUP_TIMEOUT = 45
RECONCILE_DELAY = 2
STOP_GRACE = 5
START_TIMEOUT = 300
READY_TIMEOUT = 90
TEST_TIMEOUT = 1200
DIAGNOSTIC_LIMIT = 2000


class RunnerError(RuntimeError):
    """The runner could not complete its operation."""


class RunnerTimeout(RunnerError):
    """The runner exceeded an operation's deadline."""


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("constrained", "unconstrained"), default="constrained")
    parser.add_argument("--retrieval", action="store_true", help="Run only the retrieval tests.")
    parser.add_argument("--profile", action="store_true", help="Run retrieval with Neo4j profiling enabled.")
    parser.add_argument("-k", dest="keyword", metavar="EXPRESSION", help="Filter live tests by pytest expression.")
    return parser.parse_args(argv)


def _pytest_options(args: argparse.Namespace) -> tuple[list[str], tuple[Path, ...]]:
    retrieval_only = args.mode == "unconstrained" or args.retrieval or args.profile
    target = RETRIEVAL if retrieval_only else INTEGRATION
    mode_marker = "neo4j_unconstrained" if args.mode == "unconstrained" else "not neo4j_unconstrained"
    options = [
        target.as_posix(), "--strict-markers", "-o", "addopts=", "-o", "xfail_strict=true",
        "-m", f"neo4j_live and {mode_marker}",
    ]
    if args.keyword is not None:
        options.extend(["-k", args.keyword])
    if args.profile:
        options.append("-s")
    return options, (RETRIEVAL,) if retrieval_only else FULL_LIVE_MODULES


def _verify_pytest(options: list[str], expected_modules: tuple[Path, ...]) -> int:
    import pytest

    required = {(ROOT / module).resolve() for module in expected_modules}
    retrieval = (ROOT / RETRIEVAL).resolve()

    class LiveVerification:
        def __init__(self):
            self.marker_errors: list[str] = []
            self.selected: set[str] = set()
            self.passed_calls: set[str] = set()
            self.passed_teardowns: set[str] = set()
            self.unsuccessful: set[str] = set()

        def pytest_itemcollected(self, item):
            live = item.get_closest_marker("neo4j_live") is not None
            offline = item.get_closest_marker("neo4j_offline") is not None
            unconstrained = item.get_closest_marker("neo4j_unconstrained") is not None
            if live == offline or (unconstrained and not live):
                self.marker_errors.append(
                    f"{item.nodeid}: use exactly one of neo4j_live or neo4j_offline; "
                    "neo4j_unconstrained requires neo4j_live."
                )
            elif unconstrained and item.path.resolve() != retrieval:
                self.marker_errors.append(f"{item.nodeid}: neo4j_unconstrained is restricted to retrieval.")

        def pytest_collection_finish(self, session):
            if self.marker_errors:
                raise pytest.UsageError("\n".join(self.marker_errors))
            self.selected = {item.nodeid for item in session.items}
            live_modules = {
                item.path.resolve() for item in session.items if item.get_closest_marker("neo4j_live")
            }
            if not (session.config.getoption("keyword") or "").strip() and not session.testsfailed:
                if missing := required - live_modules:
                    paths = ", ".join(sorted(path.as_posix() for path in missing))
                    pytest.exit(f"No live tests selected in: {paths}.", returncode=pytest.ExitCode.TESTS_FAILED)

        def pytest_runtest_logreport(self, report):
            if not report.passed or getattr(report, "wasxfail", None) is not None:
                self.unsuccessful.add(report.nodeid)
            elif report.when == "call":
                self.passed_calls.add(report.nodeid)
            elif report.when == "teardown":
                self.passed_teardowns.add(report.nodeid)

    verification = LiveVerification()
    status = pytest.main(options, plugins=[verification])
    if status != 0:
        return int(status)
    if (
        not verification.selected
        or verification.selected != verification.passed_calls
        or verification.selected != verification.passed_teardowns
        or verification.unsuccessful
    ):
        print("Live verification requires every selected test and teardown to pass without skips.", file=sys.stderr)
        return 1
    print(f"Verified {len(verification.selected)} passing live Neo4j tests.")
    return 0


def _write_output(stream, text: str) -> None:
    if encoding := getattr(stream, "encoding", None):
        text = text.encode(encoding, errors="backslashreplace").decode(encoding)
    stream.write(text)


def _docker(
    args: list[str], env: dict[str, str], *, context: str | None = None, timeout: int = DOCKER_TIMEOUT,
    operation: str | None = None, cleanup: bool = False,
) -> subprocess.CompletedProcess[str]:
    command = ["docker", "--context", context] if context is not None else ["docker"]
    if operation is None:
        subcommand = args[:2] if args[0] in {"network", "volume", "container", "context", "image"} else args[:1]
        operation = "docker " + " ".join(subcommand)
    try:
        # An inherited pipe can keep Windows waiting for EOF after the Docker CLI is killed.
        with (
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as stdout,
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as stderr,
        ):
            result = subprocess.run(
                [*command, *args], cwd=ROOT, env=env, stdout=stdout, stderr=stderr, timeout=timeout, check=False,
                stdin=subprocess.DEVNULL if cleanup else None,
                start_new_session=cleanup and os.name == "posix",
                creationflags=subprocess.CREATE_NO_WINDOW if cleanup and os.name == "nt" else 0,
            )
            stdout.seek(0)
            stderr.seek(0)
            output, diagnostic = stdout.read(), stderr.read()
    except subprocess.TimeoutExpired:
        raise RunnerTimeout(f"{operation} exceeded {timeout} seconds.") from None
    except OSError:
        raise RunnerError(f"Could not run {operation}. Check Docker CLI and daemon access.") from None
    if result.returncode:
        password = env.get("GRAPHRAG_TEST_NEO4J_PASSWORD")
        lines = [f"{operation} exited with status {result.returncode}."]
        for stream in (output, diagnostic):
            if password:
                stream = stream.replace(password, "[redacted]")
            if stream := stream.strip():
                lines.append(stream[-DIAGNOSTIC_LIMIT:])
        raise RunnerError("\n".join(lines))
    return subprocess.CompletedProcess(result.args, result.returncode, stdout=output, stderr=diagnostic)


def _local_context(env: dict[str, str]) -> str:
    if env.get("DOCKER_HOST"):
        raise RunnerError("Unset DOCKER_HOST and select a local Docker context.")
    context = _docker(["context", "show"], env).stdout.strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", context):
        raise RunnerError("Docker did not return a valid context name.")
    host = _docker(["context", "inspect", "--format", "{{.Endpoints.docker.Host}}", context], env).stdout.strip()
    if not (host.startswith("unix:///") or host.lower().startswith("npipe:////./pipe/")):
        raise RunnerError("Use a local Docker context with a Unix socket or Windows named pipe.")
    server = _docker(
        ["version", "--format", "{{.Server.Os}} {{.Server.APIVersion}}"], env, context=context,
    ).stdout.split()
    if not server or server[0] != "linux":
        raise RunnerError("The Neo4j integration runner requires Docker Linux containers.")
    if (
        len(server) != 2 or not re.fullmatch(r"[0-9]+\.[0-9]+", server[1])
        or tuple(map(int, server[1].split("."))) < (1, 44)
    ):
        raise RunnerError("The Neo4j integration runner requires Docker Engine 25 or later (API 1.44+).")
    return context


class ComposeRun:
    def __init__(self, context: str, env: dict[str, str]):
        self.context = context
        self.env = env
        self.project = f"graphrag-neo4j-{secrets.token_hex(16)}"
        self.test_name = f"{self.project}-tests"
        self.test_image = f"{self.test_name}:latest"
        self.owner = f"label=com.docker.compose.project={self.project}"
        self.in_cleanup = False

    def docker(self, *args: str, timeout: int = DOCKER_TIMEOUT) -> subprocess.CompletedProcess[str]:
        return _docker(list(args), self.env, context=self.context, timeout=timeout, cleanup=self.in_cleanup)

    def compose(self, *args: str, timeout: int = DOCKER_TIMEOUT) -> subprocess.CompletedProcess[str]:
        return _docker(
            ["compose", "--file", str(COMPOSE_FILE), "--project-name", self.project, *args],
            self.env, context=self.context, timeout=timeout, operation=f"docker compose {args[0]}",
            cleanup=self.in_cleanup,
        )

    def test_containers(self) -> list[str]:
        listing = self.docker(
            "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", self.owner,
            "--filter", "label=com.docker.compose.service=tests", "--filter", f"name=^/{self.test_name}$",
        ).stdout.split()
        if len(listing) > 1 or any(not re.fullmatch(r"[a-f0-9]{64}", item) for item in listing):
            raise RunnerError("Docker did not return an unambiguous test container.")
        return listing

    def has_test_image(self) -> bool:
        return bool(self.docker("image", "ls", "--quiet", "--filter", f"reference={self.test_image}").stdout.strip())

    def cleanup(self, test_id: str | None) -> None:
        self.in_cleanup = True
        tests = self.test_containers()
        if tests:
            if test_id is not None and tests != [test_id]:
                raise RunnerError("The disposable test container ID changed during the run.")
            self.docker("container", "rm", "--force", "--volumes", tests[0], timeout=CLEANUP_TIMEOUT)
            if self.test_containers():
                raise RunnerError("The disposable test container is still present.")
        # Compose's stop grace and resource removal must both fit inside our deadline.
        self.compose("down", "--timeout", str(STOP_GRACE), "--volumes", "--rmi", "local", timeout=CLEANUP_TIMEOUT)
        if self.has_test_image():
            self.docker("image", "rm", self.test_image, timeout=CLEANUP_TIMEOUT)
            if self.has_test_image():
                raise RunnerError(f"The disposable test image {self.test_image} is still present.")
        if any(self.docker(*args, "--quiet", "--filter", self.owner).stdout.strip() for args in (
            ("container", "ls", "--all"), ("network", "ls"), ("volume", "ls"),
        )):
            raise RunnerError("The integration project still has Docker resources.")


def _integration_environment() -> dict[str, str]:
    return {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("BUILDX_", "BUILDKIT_", "COMPOSE_", "GRAPHRAG_TEST_", "NEO4J_", "PYTEST_"))
        and key.upper() not in {"DOCKER_BUILDKIT", "GRAPHRAG_RUN_NEO4J_INTEGRATION", "OPENAI_API_KEY"}
    }


@contextmanager
def _isolated_builder(env, context):
    # An empty Buildx store prevents a saved builder from shadowing the context name.
    with tempfile.TemporaryDirectory(prefix="graphrag-buildx-", ignore_cleanup_errors=True) as buildx_config:
        env.update(
            DOCKER_BUILDKIT="1", COMPOSE_BAKE="false", BUILDX_BUILDER=context, BUILDX_CONFIG=buildx_config,
        )
        yield


def _execute(argv: list[str], args: argparse.Namespace) -> int:
    env = _integration_environment()
    password = secrets.token_hex(24)
    env.update(COMPOSE_DISABLE_ENV_FILE="1", GRAPHRAG_TEST_NEO4J_PASSWORD=password)
    context = _local_context(env)
    with _isolated_builder(env, context):
        run = ComposeRun(context, env)
        print(f"Neo4j integration project: {run.project}", flush=True)
        # Pulling the shared database image creates no project-owned resources.
        run.compose("pull", "--policy", "missing", "neo4j", timeout=START_TIMEOUT)
        return _run_project(run, argv, args.mode, password)


def _run_project(run: ComposeRun, argv: list[str], mode: str, password: str) -> int:
    test_id = None
    creating = True
    status = None
    cancellation = None
    defer_cancellation = True

    def cancel(signum, frame):
        nonlocal cancellation
        if cancellation is None:
            cancellation = 128 + signum
            if not defer_cancellation:
                raise KeyboardInterrupt

    previous_handlers = {}
    try:
        previous_handlers[signal.SIGINT] = signal.signal(signal.SIGINT, cancel)
        if os.name == "posix":
            previous_handlers[signal.SIGTERM] = signal.signal(signal.SIGTERM, cancel)
        try:
            try:
                defer_cancellation = False
                if cancellation is not None:
                    return cancellation
                run.compose("build", "--builder", run.context, "tests", timeout=START_TIMEOUT)
                run.compose("up", "--detach", "--wait", "--pull", "never", "neo4j", timeout=READY_TIMEOUT)
                started = run.compose(
                    "run", "--detach", "--no-deps", "-T", "--interactive=false", "--name", run.test_name,
                    "tests", *argv, timeout=START_TIMEOUT,
                ).stdout.strip()
                creating = False
                if not re.fullmatch(r"[a-f0-9]{64}", started) or run.test_containers() != [started]:
                    raise RunnerError("Docker did not return the owned integration test container.")
                test_id = started
                result = run.docker("container", "wait", test_id, timeout=TEST_TIMEOUT).stdout.strip()
                if not re.fullmatch(r"[0-9]{1,3}", result) or int(result) > 255:
                    raise RunnerError("Docker did not return a valid pytest exit status.")
                status = int(result)
                logs = run.docker("container", "logs", test_id)
                _write_output(sys.stdout, logs.stdout.replace(password, "[redacted]"))
                _write_output(sys.stderr, logs.stderr.replace(password, "[redacted]"))
            finally:
                defer_cancellation = True
        except RunnerError as error:
            if status in {None, 0}:
                status = 124 if isinstance(error, RunnerTimeout) else 1
            _write_output(sys.stderr, f"{error}\n")
        except KeyboardInterrupt:
            if status in {None, 0}:
                status = cancellation or 130
        finally:
            reconcile = creating and status in {124, 130, 143}
            cleanup_error = None
            for delay in ((0, RECONCILE_DELAY) if reconcile else (0,)):
                if delay:
                    time.sleep(delay)
                try:
                    run.cleanup(test_id)
                except RunnerError as error:
                    cleanup_error = error
                else:
                    cleanup_error = None
            if cleanup_error is not None:
                _write_output(sys.stderr, f"Could not verify cleanup for {run.project}. {cleanup_error}\n")
                if status == 0:
                    status = 124 if isinstance(cleanup_error, RunnerTimeout) else 1
            if reconcile:
                print(
                    f"Creation was interrupted. Check {run.project} in Docker context {run.context} "
                    f"for late resources, including {run.test_image}.",
                    file=sys.stderr,
                )
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)
    if cancellation is not None and status in {None, 0}:
        status = cancellation
    if status == 0:
        print(f"Live Neo4j verification and cleanup succeeded ({mode}).")
    return status if status is not None else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _arguments(argv)
    try:
        return _execute(argv, args)
    except RunnerError as error:
        _write_output(sys.stderr, f"{error}\n")
        return 124 if isinstance(error, RunnerTimeout) else 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    if sys.argv[1:2] == ["_pytest"]:
        args = _arguments(sys.argv[2:])
        os.environ["GRAPHRAG_TEST_RETRIEVAL_UNCONSTRAINED"] = "1" if args.mode == "unconstrained" else "0"
        os.environ["GRAPHRAG_TEST_RETRIEVAL_PROFILE"] = "1" if args.profile else "0"
        raise SystemExit(_verify_pytest(*_pytest_options(args)))
    raise SystemExit(main())
