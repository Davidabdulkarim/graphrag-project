"""Exercise disposable local infrastructure without using project credentials."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets

from run_neo4j_integration import RunnerError, _docker, _integration_environment, _isolated_builder, _local_context

COMPOSE = Path(__file__).with_name("persistence").resolve() / "compose.yml"


def check_enterprise(compose, publisher):
    """Block release after a real answer is prepared, then switch the graph."""
    compose(*publisher, "wait", "publish")
    compose("up", "--wait", "enterprise")
    client = ("exec", "-T", "enterprise", "python")
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(compose, *client, "check_enterprise.py")
        try:
            compose(*client, "check_login.py", "wait")
        except RunnerError:
            worker.result(timeout=100)
            raise
        try:
            compose(*publisher, "resume", "publish")
            # B has been activated and read. Keep its original volume until
            # the authenticated reader has finished its next question.
            compose(*publisher, "wait", "replace")
            compose(*client, "check_login.py", "resume")
        except RunnerError:
            compose(*client, "check_login.py", "abort")
            raise
        worker.result()
    compose("run", "--rm", "--no-deps", "probe", "python", "-c",
            "from check_audit import check_enterprise_events; check_enterprise_events()")


def check_graphs(compose, env, *, enterprise=False):
    """Only the host can change graph mode or volumes. Never mount the Docker socket."""
    compose("up", "--wait", "--wait-timeout", "100", "graph-a", "graph-b", "governance")
    recreate = ("up", "--wait", "--wait-timeout", "100", "--force-recreate", "--no-deps")
    execute = ("exec", "-T", "governance", "python", "check_graphs.py")
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(compose, *execute)
        try:
            for step in ("a", "b", "replace"):
                if step == "replace" and enterprise:
                    check_enterprise(compose, execute)
                else:
                    compose(*execute, "wait", step)
                if step == "replace":
                    # A new empty volume needs a first boot to create neo4j.
                    # Never start the original sealed B volume writable again.
                    env["GRAPH_B_VOLUME"] = "replacement-data"
                    env["GRAPH_B_READ_ONLY"] = "false"
                    compose(*recreate, "graph-b")
                    env["GRAPH_B_READ_ONLY"] = "true"
                else:
                    env[f"GRAPH_{step.upper()}_READ_ONLY"] = "true"
                service = "graph-a" if step == "a" else "graph-b"
                compose(*recreate, service)
                compose(*execute, "resume", step)
        except RunnerError:
            if not worker.done():
                compose(*execute, "abort")
            if not enterprise or worker.done():
                worker.result(timeout=15)
            raise
        worker.result()


def check_login(compose):
    compose("up", "--wait", "keycloak", "login-test")
    execute = ("exec", "-T", "login-test", "python", "check_login.py")
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(compose, *execute)
        try:
            compose(*execute, "wait")
        except RunnerError:
            worker.result(timeout=100)
            raise
        try:
            compose("exec", "-T", "keycloak", "bash", "-ec",
                    '/opt/keycloak/bin/kcadm.sh update users/00000000-0000-4000-8000-000000000001 '
                    '-r synthetic -s enabled=false --no-config --server http://localhost:8080 '
                    '--realm master --user fixture-admin --password "$KC_BOOTSTRAP_ADMIN_PASSWORD"')
            compose(*execute, "resume")
        except RunnerError:
            compose(*execute, "abort")
            raise
        worker.result()


def run(identity: bool, *, governance: bool = False, enterprise: bool = False) -> None:
    env = _integration_environment()
    env["COMPOSE_DISABLE_ENV_FILE"] = "1"
    context = _local_context(env)
    with _isolated_builder(env, context):
        _run_project(env, context, identity or enterprise, governance or enterprise, enterprise)


def _run_project(env, context, identity, governance, enterprise):
    project = "graphrag-pg-" + secrets.token_hex(16)
    names = ("BOOTSTRAP", "MIGRATOR", "READER", "PUBLISHER", "INGESTION",
             "AUDIT_READER", "AUDIT_WRITER", "DELIVERY", "IDENTITY_ADMIN", "IDENTITY",
             "REALM_ADMIN", "ALICE", "BOB", "CLIENT")
    if governance:
        names += ("GRAPH_A", "GRAPH_B")
        env.update(GRAPH_A_READ_ONLY="false", GRAPH_B_READ_ONLY="false", GRAPH_B_VOLUME="graph-b-data")
    passwords = {f"{name}_PASSWORD": secrets.token_hex(32) for name in names}
    env.update(passwords)

    def compose(*args: str, cleanup: bool = False) -> None:
        cmd = ["compose", "--file", str(COMPOSE), "--project-name", project]
        if governance:
            cmd.extend(["--file", str(COMPOSE.with_name("graphs.yml"))])
        if enterprise:
            cmd.extend(["--file", str(COMPOSE.with_name("enterprise.yml"))])
        if identity:
            cmd.extend(["--profile", "identity"])
        try:
            timeout = 120 if cleanup else (600 if governance or identity else 300)
            _docker([*cmd, *args], env.copy(), context=context, timeout=timeout, cleanup=cleanup)
        except RunnerError as exc:
            message = str(exc)
            for value in passwords.values():
                message = message.replace(value, "[redacted]")
            raise RunnerError(message) from None

    compose("config", "--quiet")
    print(f"Starting isolated project {project}", flush=True)
    try:
        compose("build", "--builder", context, "migrate")
        if identity:
            compose("build", "--builder", context, "login-test")
            compose("up", "--detach", "keycloak")
        compose("up", "--wait", "postgres")
        compose("run", "--rm", "--no-deps", "probe", "python", "probe.py", "unmigrated")
        compose("run", "--rm", "--no-deps", "migrate", "python", "-c",
                "import os; from graphrag.persistence.migrate import upgrade; "
                "upgrade(os.environ['MIGRATOR_PASSWORD'], revision='0001_boundaries'); "
                "upgrade(os.environ['MIGRATOR_PASSWORD'], revision='0003_publications')")
        compose("run", "--rm", "--no-deps", "probe", "python", "check_controller.py")
        compose("run", "--rm", "--no-deps", "migrate", "python", "-c",
                "import os; from graphrag.persistence.migrate import upgrade; "
                "upgrade(os.environ['MIGRATOR_PASSWORD'], revision='0004_attempt_evidence')")
        compose("run", "--rm", "--no-deps", "migrate")
        compose("run", "--rm", "--no-deps", "probe")
        compose("restart", "postgres")
        compose("up", "--wait", "postgres")
        compose("run", "--rm", "--no-deps", "probe")
        compose("run", "--rm", "--no-deps", "migrate")
        compose("run", "--rm", "--no-deps", "probe")
        if governance:
            check_graphs(compose, env, enterprise=enterprise)
        if identity:
            check_login(compose)
            compose("run", "--rm", "--no-deps", "probe", "python", "-c",
                    "from check_audit import check_login_events; check_login_events()")
        compose("run", "--rm", "--no-deps", "probe", "python", "-m", "pytest",
                "-q", "--tb=short", "check_controller.py", "check_lifecycle.py", "check_audit.py",
                "-k", "not saturation_last and not delivery_after_restart")
        compose("restart", "postgres")
        compose("up", "--wait", "postgres")
        compose("run", "--rm", "--no-deps", "probe", "python", "-m", "pytest",
                "-q", "--tb=short", "check_lifecycle.py::test_saturation_last",
                "check_audit.py::test_delivery_after_restart")
    finally:
        try:
            compose("down", "--volumes", "--rmi", "local", "--remove-orphans", cleanup=True)
        finally:
            if env.get("GRAPH_B_VOLUME") == "replacement-data" and governance:
                # Compose prunes unused volume definitions from its effective model.
                env["GRAPH_B_VOLUME"] = "graph-b-data"
                compose("down", "--volumes", cleanup=True)
        owner = f"label=com.docker.compose.project={project}"
        for resource in ("container", "network", "volume"):
            listing = ["container", "ls", "--all"] if resource == "container" else [resource, "ls"]
            if _docker([*listing, "--quiet", "--filter", owner], env, context=context).stdout.strip():
                raise RunnerError(f"Check remaining {resource} resources for {project}.")
        images = ["image", "ls", "--quiet", "--filter", f"reference={project}-*:latest"]
        if _docker(images, env, context=context).stdout.strip():
            raise RunnerError(f"Check remaining test images for {project}.")
    print("Persistence integration passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", action="store_true", help="Exercise isolated Keycloak browser login")
    parser.add_argument("--governance", action="store_true", help="Exercise two disposable Neo4j Community stores")
    parser.add_argument("--enterprise", action="store_true", help="Join synthetic browser, graph and audit scenarios")
    try:
        options = parser.parse_args()
        run(options.identity, governance=options.governance, enterprise=options.enterprise)
    except RunnerError as exc:
        raise SystemExit(str(exc)) from None
