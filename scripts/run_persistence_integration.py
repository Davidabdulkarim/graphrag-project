"""Exercise disposable local infrastructure without using project credentials."""

import argparse
import os
from pathlib import Path
import secrets

from run_neo4j_integration import RunnerError, _docker, _local_context

COMPOSE = Path(__file__).with_name("persistence").resolve() / "compose.yml"


def run(identity: bool) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    env["COMPOSE_DISABLE_ENV_FILE"] = "1"
    context = _local_context(env)
    project = "graphrag-pg-" + secrets.token_hex(16)
    names = ("BOOTSTRAP", "MIGRATOR", "READER", "PUBLISHER", "INGESTION",
             "AUDIT_READER", "AUDIT_WRITER", "IDENTITY_ADMIN", "IDENTITY")
    passwords = {f"{name}_PASSWORD": secrets.token_hex(32) for name in names}
    env.update(passwords)

    def compose(*args: str, cleanup: bool = False) -> None:
        cmd = ["compose", "--file", str(COMPOSE), "--project-name", project]
        if identity:
            cmd.extend(["--profile", "identity"])
        try:
            _docker([*cmd, *args], env, context=context, timeout=60 if cleanup else 300, cleanup=cleanup)
        except RunnerError as exc:
            message = str(exc)
            for value in passwords.values():
                message = message.replace(value, "[redacted]")
            raise RunnerError(message) from None

    compose("config", "--quiet")
    print(f"Starting isolated project {project}", flush=True)
    try:
        compose("build", "migrate")
        compose("up", "--wait", "postgres")
        compose("run", "--rm", "--no-deps", "probe", "python", "probe.py", "unmigrated")
        compose("run", "--rm", "--no-deps", "migrate", "python", "-c",
                "import os; from graphrag.persistence.migrate import upgrade; "
                "upgrade(os.environ['MIGRATOR_PASSWORD'], revision='0001_boundaries')")
        compose("run", "--rm", "--no-deps", "migrate")
        compose("run", "--rm", "--no-deps", "probe")
        compose("restart", "postgres")
        compose("up", "--wait", "postgres")
        compose("run", "--rm", "--no-deps", "probe")
        compose("run", "--rm", "--no-deps", "migrate")
        compose("run", "--rm", "--no-deps", "probe")
        compose("run", "--rm", "--no-deps", "probe", "python", "-m", "pytest",
                "-q", "--tb=short", "check_controller.py", "check_lifecycle.py", "-k", "not saturation_last")
        compose("restart", "postgres")
        compose("up", "--wait", "postgres")
        compose("run", "--rm", "--no-deps", "probe", "python", "-m", "pytest",
                "-q", "--tb=short", "check_lifecycle.py::test_saturation_last")
        if identity:
            compose("up", "--wait", "keycloak")
    finally:
        compose("down", "--volumes", "--rmi", "local", "--remove-orphans", cleanup=True)
        owner = f"label=com.docker.compose.project={project}"
        for resource in ("container", "network", "volume"):
            listing = ["container", "ls", "--all"] if resource == "container" else [resource, "ls"]
            if _docker([*listing, "--quiet", "--filter", owner], env, context=context).stdout.strip():
                raise RunnerError(f"Check remaining {resource} resources for {project}.")
        images = ["image", "ls", "--quiet", "--filter", f"reference={project}-migrate:latest"]
        if _docker(images, env, context=context).stdout.strip():
            raise RunnerError(f"Check remaining migration image for {project}.")
    print("Persistence integration passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", action="store_true", help="Also check isolated Keycloak readiness")
    try:
        run(parser.parse_args().identity)
    except RunnerError as exc:
        raise SystemExit(str(exc)) from None
