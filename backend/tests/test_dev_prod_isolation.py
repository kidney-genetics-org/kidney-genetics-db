"""Development commands must not be able to reach production containers, volumes or data."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DESTRUCTIVE_TARGETS = ["clean-all", "db-drop", "db-reset", "db-clean", "db-restore-full"]

pytestmark = pytest.mark.unit
needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")


def _compose(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text())


def test_dev_and_prod_use_different_compose_projects():
    dev = _compose("docker-compose.yml")["name"]
    assert dev == _compose("docker-compose.services.yml")["name"]
    assert _compose("docker-compose.prod.test.yml")["name"] != dev

    # Production volumes are named after the checkout directory; a `name:` would orphan them
    assert "name" not in _compose("docker-compose.prod.yml")
    assert all(not volume for volume in _compose("docker-compose.prod.yml")["volumes"].values())


def test_prod_refuses_to_start_without_a_database_password():
    services = _compose("docker-compose.prod.yml")["services"]
    for name in ("postgres", "db-backup"):
        assert services[name]["environment"]["POSTGRES_PASSWORD"].startswith(
            "${POSTGRES_PASSWORD:?"
        )


def test_postgres_clients_match_the_server_major_version():
    server = re.search(r"^FROM postgres:(\d+)", (ROOT / "postgres/Dockerfile").read_text(), re.M)
    client = re.search(r"postgresql-client-(\d+)", (ROOT / "backend/Dockerfile").read_text())
    backup = _compose("docker-compose.prod.yml")["services"]["db-backup"]["image"]
    assert server and client
    assert client[1] == server[1] == backup.rsplit(":", 1)[1]


@pytest.fixture
def run_make(tmp_path):
    """Run make with a docker that only records its calls and reports the given containers.

    The other commands that change anything are no-ops, so a broken guard fails the test
    instead of cleaning the machine it runs on.
    """
    log = tmp_path / "docker.log"
    log.touch()
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\necho "$*" >> "$DOCKER_LOG"\n[ "$1" = ps ] && echo "$DOCKER_NAMES"\nexit 0\n'
    )
    docker.chmod(0o755)
    for tool in ("pkill", "uv", "rm", "find"):
        (tmp_path / tool).write_text("#!/bin/sh\nexit 0\n")
        (tmp_path / tool).chmod(0o755)

    def run(*args: str, containers: str = ""):
        env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
        env |= {"DOCKER_LOG": str(log), "DOCKER_NAMES": containers}
        env.pop("CONFIRM", None)
        result = subprocess.run(
            ["make", *args], cwd=ROOT, env=env, input="\n", capture_output=True, text=True
        )
        return result, log.read_text().splitlines()

    return run


@needs_make
@pytest.mark.parametrize("target", DESTRUCTIVE_TARGETS)
def test_destructive_target_needs_a_typed_confirmation(run_make, target):
    result, docker_calls = run_make(target)
    assert result.returncode != 0
    assert "Cancelled" in result.stdout
    assert [c for c in docker_calls if not c.startswith("ps")] == []


@needs_make
@pytest.mark.parametrize("target", DESTRUCTIVE_TARGETS)
def test_destructive_target_refuses_on_a_production_host(run_make, target):
    result, docker_calls = run_make(target, "CONFIRM=yes", containers="kidney_genetics_backend")
    assert result.returncode != 0
    assert "Production containers" in result.stdout
    assert [c for c in docker_calls if not c.startswith("ps")] == []


@needs_make
@pytest.mark.parametrize("target", ["prod-build", "prod-up", "prod-down", "prod-restart"])
def test_prod_target_interpolates_from_the_production_env_file(run_make, target):
    result, _ = run_make("-n", target)
    compose = [line for line in result.stdout.splitlines() if "docker-compose.prod.yml" in line]
    assert compose and all("--env-file .env.production" in line for line in compose)
