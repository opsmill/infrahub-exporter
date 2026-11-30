"""Prepare the Docker context used by Infrahub's testcontainers fixtures."""

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from infrahub_sdk import Config, InfrahubClient


@pytest.fixture(scope="session", autouse=True)
def docker_engine() -> None:
    """Fail clearly when the explicitly selected integration suite cannot start."""
    if not os.environ.get("DOCKER_HOST") and not Path("/var/run/docker.sock").exists():
        try:
            context = subprocess.run(
                [
                    "docker",
                    "context",
                    "inspect",
                    "--format",
                    "{{.Endpoints.docker.Host}}",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            context = None
        if context and context.returncode == 0 and context.stdout.strip():
            os.environ["DOCKER_HOST"] = context.stdout.strip()

    try:
        status = subprocess.run(
            ["docker", "info"], capture_output=True, check=False, timeout=15
        )
    except (OSError, subprocess.SubprocessError):
        pytest.fail("Docker is required for Infrahub integration tests", pytrace=False)
    if status.returncode != 0:
        pytest.fail("Docker is required for Infrahub integration tests", pytrace=False)

    # Compose versions affected by docker/compose#13899 reject zero-replica services
    # during `up --wait`; one background worker avoids that Compose error.
    os.environ.setdefault("INFRAHUB_TESTING_TASKMGR_BACKGROUND_SVC_REPLICAS", "1")


@pytest.fixture(scope="session")
def infrahub_stack_directory(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return Path(tmp_path_factory.mktemp("infrahub-exporter"))


@pytest.fixture(scope="session")
def infrahub_container(
    docker_engine: None, infrahub_stack_directory: Path
) -> Iterator[tuple[str, str]]:
    """Start one Infrahub stack and share it across the integration suite."""
    from infrahub_testcontainers import __version__ as testcontainers_version
    from infrahub_testcontainers.container import (
        PROJECT_ENV_VARIABLES,
        InfrahubDockerCompose,
    )

    directory = infrahub_stack_directory
    for key in (
        "INFRAHUB_TESTING_LOCAL_REMOTE_GIT_DIRECTORY",
        "INFRAHUB_TESTING_LOCAL_DB_BACKUP_DIRECTORY",
    ):
        (directory / PROJECT_ENV_VARIABLES[key]).mkdir(exist_ok=True)

    version = os.getenv("INFRAHUB_TESTING_IMAGE_VER") or testcontainers_version
    compose = InfrahubDockerCompose.init(directory=directory, version=version)
    try:
        compose.start()
    except Exception as exc:
        try:
            stdout, stderr = compose.get_logs()
        except Exception as log_exc:
            stdout, stderr = "", f"Unable to collect container logs: {log_exc}"
        finally:
            compose.stop()
        pytest.fail(
            f"Infrahub test stack failed to start: {exc}\n{stdout}\n{stderr}",
            pytrace=False,
        )

    try:
        address = f"http://localhost:{compose.get_services_port()['server']}"
        token = PROJECT_ENV_VARIABLES["INFRAHUB_TESTING_INITIAL_ADMIN_TOKEN"]
        yield address, token
    finally:
        compose.stop()


@pytest.fixture
def client(infrahub_container: tuple[str, str]) -> InfrahubClient:
    address, token = infrahub_container
    return InfrahubClient(address=address, config=Config(api_token=token))
