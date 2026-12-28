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
        assert services[name]["environment"]["POSTGRES_PASSWORD"] == (
            "${POSTGRES_PASSWORD:?set it in .env.production and pass --env-file .env.production}"
        )


def test_postgres_clients_match_the_server_major_version():
    server = re.search(r"^FROM postgres:(\d+)", (ROOT / "postgres/Dockerfile").read_text(), re.M)
    assert server
    backup = _compose("docker-compose.prod.yml")["services"]["db-backup"]["image"]
    assert backup.rsplit(":", 1)[1] == server[1]
    # The image runs backup and restore; CI runs their tests, which skip on another client
    for name in ("backend/Dockerfile", ".github/workflows/ci.yml"):
        text = (ROOT / name).read_text()
        assert set(re.findall(r"postgresql-client-(\d+)", text)) == {server[1]}, name
        assert set(re.findall(r"/usr/lib/postgresql/(\d+)/bin", text)) == {server[1]}, name


def test_mcp_gets_the_service_token_that_the_backend_expects():
    for name in ("docker-compose.yml", "docker-compose.prod.yml"):
        services = _compose(name)["services"]
        token = services["mcp"]["environment"]["KGDB_MCP_BACKEND_SERVICE_TOKEN"]
        assert token == "${MCP_SERVICE_TOKEN:-}", name
    # In production the backend reads it from its env_file
    assert (
        _compose("docker-compose.yml")["services"]["backend"]["environment"]["MCP_SERVICE_TOKEN"]
        == "${MCP_SERVICE_TOKEN:-}"
    )
    for name in (".env.example", ".env.production.example"):
        assert re.search(r"^# ?MCP_SERVICE_TOKEN=", (ROOT / name).read_text(), re.M), name


# Records its calls and keeps volumes as files, so tests can start from any set of volumes.
FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$FAKE_DIR/docker.log"
for last; do :; done
case "$1 $2" in
  "ps "*) echo "$DOCKER_NAMES" ;;
  "volume inspect") test -e "$FAKE_DIR/volumes/$last" ;;
  "volume create") : > "$FAKE_DIR/volumes/$last" ;;
  "volume rm") /bin/rm "$FAKE_DIR/volumes/$last" ;;
  "run "*) test ! -e "$FAKE_DIR/copy-fails" ;;
esac
"""


@pytest.fixture
def checkout(tmp_path):
    """A copy of the Makefile, without the developer's own .env files and backups."""
    path = tmp_path / "kidney-genetics-db"
    path.mkdir()
    shutil.copy(ROOT / "Makefile", path)
    return path


@pytest.fixture
def volumes(tmp_path):
    """The directory in which the fake docker keeps its volumes."""
    path = tmp_path / "fake" / "volumes"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def run_make(tmp_path, checkout, volumes):
    """Run make with the fake docker, reporting the given containers as running.

    The other commands that change anything are no-ops, so a broken guard fails the test
    instead of cleaning the machine it runs on.
    """
    fake = tmp_path / "fake"
    log = fake / "docker.log"
    (fake / "docker").write_text(FAKE_DOCKER)
    (fake / "docker").chmod(0o755)
    for tool in ("pkill", "uv", "rm", "find", "sleep"):
        (fake / tool).write_text("#!/bin/sh\nexit 0\n")
        (fake / tool).chmod(0o755)

    def run(*args: str, containers: str = ""):
        env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
        env |= {"FAKE_DIR": str(fake), "DOCKER_NAMES": containers}
        for name in ("CONFIRM", "FRESH", "OLD_DEV_PROJECT", "NPM_SHARED_NETWORK_NAME"):
            env.pop(name, None)
        log.write_text("")
        result = subprocess.run(
            ["make", *args], cwd=checkout, env=env, input="\n", capture_output=True, text=True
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
@pytest.mark.parametrize("target", ["dev-import-volumes", "hybrid-down", *DESTRUCTIVE_TARGETS])
def test_a_partly_stopped_production_stack_counts_as_production(run_make, volumes, target):
    # The name is not enough: the dev stacks call their PostgreSQL container the same
    (volumes / OLD).touch()
    postgres = "kidney_genetics_postgres other_net,kidney_genetics_internal_net"
    result, docker_calls = run_make(target, "CONFIRM=yes", containers=postgres)
    assert result.returncode != 0
    assert "Production containers" in result.stdout
    assert [c for c in docker_calls if not c.startswith("ps")] == []


@needs_make
def test_running_dev_containers_do_not_count_as_production(run_make):
    postgres = "kidney_genetics_postgres kidney-genetics-db-dev_default"
    result, _ = run_make("db-drop", "CONFIRM=yes", containers=postgres)
    assert result.returncode == 0, result.stdout


@needs_make
@pytest.mark.parametrize("target", ["prod-build", "prod-up", "prod-down", "prod-restart"])
def test_prod_target_interpolates_from_the_production_env_file(run_make, target):
    result, _ = run_make("-n", target)
    compose = [line for line in result.stdout.splitlines() if "docker-compose.prod.yml" in line]
    assert compose and all("--env-file .env.production" in line for line in compose)


@needs_make
@pytest.mark.parametrize("target", ["prod-test-up", "prod-test-down", "prod-test-logs"])
def test_prod_test_target_uses_the_prod_test_file(run_make, target):
    result, docker_calls = run_make(target)
    assert result.returncode == 0, result.stderr
    assert [c for c in docker_calls if c.startswith("compose -f docker-compose.prod.test.yml ")]


@needs_make
@pytest.mark.parametrize(
    ("network", "starts"),
    [
        ("npm_default,kidney_genetics_internal_net", False),
        # Its own containers, for a restart after a new build
        ("kidney-genetics-db-prodtest_kidney_genetics_internal", True),
    ],
)
def test_test_mode_does_not_start_next_to_production(run_make, network, starts):
    result, docker_calls = run_make("prod-test-up", containers=network)
    assert (result.returncode == 0) is starts, result.stdout
    assert docker_calls[0].startswith("ps -a ")  # a stopped container keeps its name too
    assert any(" up " in f"{call} " for call in docker_calls) is starts


def test_recursive_make_calls_stand_alone():
    """make runs a recipe line with $(MAKE) even with -n, including everything else on it."""
    recipes = (ROOT / "Makefile").read_text().replace("\\\n", " ").splitlines()
    calls = [line for line in recipes if line.startswith("\t") and "$(MAKE)" in line]
    assert calls
    assert [c for c in calls if not re.fullmatch(r"\t@?\$\(MAKE\) [^;&|]*", c)] == []


@needs_make
def test_restore_dry_run_does_not_touch_the_database(run_make, checkout):
    dump = checkout / "backups" / "20260101_000000" / "database_full.sql"
    dump.parent.mkdir(parents=True)
    dump.write_text("SELECT 1;")

    _, docker_calls = run_make("-n", "db-restore-full", "CONFIRM=yes", "BACKUP=20260101_000000")
    assert docker_calls == []

    result, docker_calls = run_make("db-restore-full", "CONFIRM=yes", "BACKUP=20260101_000000")
    assert result.returncode == 0, result.stderr
    drop, restore = [c for c in docker_calls if " psql " in c]
    assert "DROP DATABASE" in drop
    assert "--single-transaction" in restore


@needs_make
@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({}, "npm_default"),
        ({".env": "NPM_SHARED_NETWORK_NAME=from_env\n"}, "from_env"),
        (
            {
                ".env": "NPM_SHARED_NETWORK_NAME=from_env\n",
                ".env.production": 'A=1\nNPM_SHARED_NETWORK_NAME="proxy-net"  # shared\n',
            },
            "proxy-net",
        ),
        ({".env.production": "# NPM_SHARED_NETWORK_NAME=commented\n"}, "npm_default"),
    ],
)
def test_npm_network_name_comes_from_the_env_files(run_make, checkout, files, expected):
    for name, text in files.items():
        (checkout / name).write_text(text)
    result, docker_calls = run_make("npm-network-check")
    assert result.returncode == 0, result.stderr
    assert docker_calls == [f"network inspect {expected}"]


OLD, NEW = "kidney-genetics-db_postgres_data", "kidney-genetics-db-dev_postgres_data"


def _changed_old_volume(docker_calls):
    """Calls that delete an old volume or mount one writable."""
    old = r"kidney-genetics-db_\w+"
    return [c for c in docker_calls if re.search(rf"volume rm.* {old}|-v {old}:(?!/from:ro )", c)]


@needs_make
@pytest.mark.parametrize("target", ["hybrid-up", "services-up", "dev-up"])
def test_start_stops_when_the_old_database_was_not_imported(run_make, volumes, target):
    (volumes / OLD).touch()
    result, docker_calls = run_make(target)
    assert result.returncode != 0
    assert "make dev-import-volumes" in result.stdout
    assert "FRESH=yes" in result.stdout
    assert not [c for c in docker_calls if " up " in c]

    result, docker_calls = run_make(target, "FRESH=yes")
    assert result.returncode == 0, result.stdout
    assert [c for c in docker_calls if " up " in c]


@needs_make
@pytest.mark.parametrize("existing", [[], [NEW], [OLD, NEW]])
def test_start_needs_no_import_without_old_data_or_with_a_new_database(run_make, volumes, existing):
    for name in existing:
        (volumes / name).touch()
    result, _ = run_make("services-up")
    assert result.returncode == 0, result.stdout


@needs_make
def test_import_copies_the_old_volumes(run_make, volumes):
    (volumes / OLD).touch()
    (volumes / "kidney-genetics-db_redis_data").touch()
    result, docker_calls = run_make("dev-import-volumes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Done" in result.stdout
    assert {v.name for v in volumes.iterdir()} == {
        OLD,
        NEW,
        "kidney-genetics-db_redis_data",
        "kidney-genetics-db-dev_redis_data",
    }
    assert _changed_old_volume(docker_calls) == []
    assert run_make("services-up")[0].returncode == 0


@needs_make
def test_old_project_name_is_normalised_like_compose_does(run_make, volumes):
    (volumes / "myrepo_postgres_data").touch()
    result, docker_calls = run_make("dev-import-volumes", "OLD_DEV_PROJECT=_My.Repo")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "compose -p myrepo -f docker-compose.yml down" in docker_calls
    assert (volumes / NEW).exists()


@needs_make
def test_import_fails_when_a_new_database_is_in_the_way(run_make, volumes):
    (volumes / OLD).touch()
    (volumes / NEW).touch()
    result, docker_calls = run_make("dev-import-volumes")
    assert result.returncode != 0
    assert "Done" not in result.stdout
    assert f"docker volume rm {NEW}" in result.stdout
    assert not [c for c in docker_calls if c.startswith(("run", "volume rm"))]


@needs_make
def test_import_fails_when_there_is_no_old_database(run_make):
    result, _ = run_make("dev-import-volumes")
    assert result.returncode != 0
    assert "Done" not in result.stdout
    assert "OLD_DEV_PROJECT" in result.stdout


@needs_make
def test_interrupted_import_is_repeated_and_not_used(run_make, volumes):
    (volumes / OLD).touch()
    copy_fails = volumes.parent / "copy-fails"
    copy_fails.touch()
    result, docker_calls = run_make("dev-import-volumes")
    assert result.returncode != 0
    assert "Done" not in result.stdout

    # The partial copy must not be started, not even on request
    for args in (["services-up"], ["dev-up", "FRESH=yes"]):
        result, docker_calls = run_make(*args)
        assert result.returncode != 0
        assert "make dev-import-volumes" in result.stdout
        assert not [c for c in docker_calls if " up " in c]

    copy_fails.unlink()
    result, docker_calls = run_make("dev-import-volumes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Done" in result.stdout
    assert [c for c in docker_calls if c.startswith("run ") and f"-v {NEW}:/to" in c]
    assert _changed_old_volume(docker_calls) == []
    assert {v.name for v in volumes.iterdir()} == {OLD, NEW}
    assert run_make("services-up")[0].returncode == 0
