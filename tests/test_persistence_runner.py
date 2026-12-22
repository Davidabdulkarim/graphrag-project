"""Exercise builder selection without invoking a daemon or sending a build context."""

from pathlib import Path
from types import SimpleNamespace

import pytest

@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_persistence_integration
    return run_persistence_integration


@pytest.mark.parametrize("fail", [False, True])
def test_local_builder_for_every_build(runner, monkeypatch, tmp_path, fail):
    context = "desktop-linux"
    for key, value in {
        "BUILDX_BUILDER": "remote", "BUILDX_CONFIG": str(tmp_path),
        "BUILDX_BAKE_FILE": "remote", "BUILDKIT_HOST": "tcp://remote", "DOCKER_BUILDKIT": "0",
        "COMPOSE_BAKE": "true", "COMPOSE_FILE": "other", "COMPOSE_ENV_FILES": "other",
    }.items():
        monkeypatch.setenv(key, value)
    configs, builds = set(), []

    def local(env):
        assert not any(key.upper().startswith(("BUILDX_", "BUILDKIT_")) for key in env)
        assert "DOCKER_BUILDKIT" not in env
        return context

    def docker(args, env, **options):
        assert options["context"] == env["BUILDX_BUILDER"] == context
        assert env["COMPOSE_BAKE"] == "false" and env["DOCKER_BUILDKIT"] == "1"
        assert env["COMPOSE_DISABLE_ENV_FILE"] == "1" and "COMPOSE_ENV_FILES" not in env
        config = Path(env["BUILDX_CONFIG"])
        assert config.is_dir() and config != tmp_path
        if not configs:
            assert not list(config.iterdir())
        configs.add(config)
        if "build" in args:
            assert args[-4:-1] == ["build", "--builder", context]
            builds.append(args[-1])
            if fail and args[-1] == "login-test":
                raise runner.RunnerError("build failed")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(runner, "_local_context", local)
    monkeypatch.setattr(runner, "_docker", docker)
    if fail:
        with pytest.raises(runner.RunnerError, match="build failed"):
            runner.run(True)
    else:
        runner.run(True)
    assert builds == ["migrate", "login-test"]
    assert len(configs) == 1 and not configs.pop().exists()
