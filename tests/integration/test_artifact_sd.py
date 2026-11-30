"""Exercise the experimental Prometheus service discovery artifact."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from infrahub_sdk import InfrahubClient
from infrahub_sdk.node.relationship import RelationshipManager


PROTOTYPE = Path(__file__).resolve().parents[2] / "examples" / "artifact-sd"


def make_repository(stack_directory: Path, tmp_path: Path) -> str:
    worktree = tmp_path / "artifact-sd"
    shutil.copytree(PROTOTYPE, worktree)
    remote_name = f"exporter-sd-{uuid.uuid4().hex[:8]}.git"
    remote = stack_directory / "repos" / remote_name
    for command in (
        ["git", "init", "-b", "main", str(worktree)],
        ["git", "-C", str(worktree), "add", "."],
        [
            "git",
            "-C",
            str(worktree),
            "-c",
            "user.name=Infrahub Exporter Test",
            "-c",
            "user.email=exporter@example.invalid",
            "commit",
            "-m",
            "Add Prometheus artifact prototype",
        ],
        ["git", "clone", "--bare", str(worktree), str(remote)],
    ):
        subprocess.run(command, capture_output=True, text=True, check=True)
    return f"/remote/{remote_name}"


async def wait_for_node(client: InfrahubClient, kind: str, **filters: Any) -> Any:
    for _ in range(90):
        nodes = await client.filters(kind=kind, **filters)
        if nodes:
            return nodes[0]
        await asyncio.sleep(1)
    raise AssertionError(f"Timed out waiting for {kind} {filters}")


async def wait_for_artifact(
    http: httpx.AsyncClient,
    client: InfrahubClient,
    root_id: str,
    expected: list[str],
) -> str:
    for _ in range(120):
        artifacts = await client.filters(kind="CoreArtifact", object__ids=[root_id])
        if artifacts:
            response = await http.get(f"/api/artifact/{artifacts[0].id}?branch=main")
            if response.status_code == 200:
                assert response.headers["content-type"] == "application/json"
                body = response.json()
                if sorted(
                    target for group in body for target in group["targets"]
                ) == sorted(expected):
                    return artifacts[0].id
        await asyncio.sleep(1)
    raise AssertionError(f"Timed out waiting for target list {expected}")


def start_prometheus(
    tmp_path: Path, infrahub_address: str, token: str, artifact_id: str
) -> tuple[str, str]:
    config_path = tmp_path / "prometheus.yml"
    token_path = tmp_path / "infrahub.token"
    token_path.write_text(token, encoding="utf-8")
    config = {
        "global": {"scrape_interval": "30s"},
        "scrape_configs": [
            {
                "job_name": "artifact-sd",
                "http_sd_configs": [
                    {
                        "url": infrahub_address.replace(
                            "localhost", "host.docker.internal"
                        )
                        + f"/api/artifact/{artifact_id}?branch=main",
                        "refresh_interval": "2s",
                        "http_headers": {
                            "X-INFRAHUB-KEY": {
                                "files": ["/etc/prometheus/infrahub.token"]
                            }
                        },
                    }
                ],
            }
        ],
    }
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    name = f"exporter-artifact-sd-{uuid.uuid4().hex[:8]}"
    run = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "--name",
            name,
            "--add-host=host.docker.internal:host-gateway",
            "-p",
            "127.0.0.1::9090",
            "-v",
            f"{config_path}:/etc/prometheus/prometheus.yml:ro",
            "-v",
            f"{token_path}:/etc/prometheus/infrahub.token:ro",
            "prom/prometheus:v3.16.0",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    container_id = run.stdout.strip()
    try:
        port = (
            subprocess.run(
                ["docker", "port", container_id, "9090/tcp"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            .stdout.strip()
            .rsplit(":", 1)[-1]
        )
    except (OSError, subprocess.SubprocessError):
        # The caller only stops containers it receives an ID for.
        subprocess.run(
            ["docker", "stop", container_id], capture_output=True, timeout=30
        )
        raise
    return container_id, f"http://127.0.0.1:{port}"


async def wait_for_prometheus(prometheus_url: str, expected: list[str]) -> None:
    async with httpx.AsyncClient(base_url=prometheus_url, timeout=5) as http:
        for _ in range(45):
            try:
                response = await http.get("/api/v1/targets")
                response.raise_for_status()
                targets = response.json()["data"]["activeTargets"]
                addresses = sorted(
                    target["discoveredLabels"]["__address__"]
                    for target in targets
                    if target["labels"]["job"] == "artifact-sd"
                )
                if addresses == sorted(expected):
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)
    raise AssertionError(f"Prometheus did not discover targets {expected}")


@pytest.mark.integration
async def test_artifact_serves_and_regenerates_prometheus_targets(
    client: InfrahubClient,
    infrahub_container: tuple[str, str],
    infrahub_stack_directory: Path,
    tmp_path: Path,
) -> None:
    address, token = infrahub_container
    schema = yaml.safe_load((PROTOTYPE / "schema.yml").read_text(encoding="utf-8"))
    await client.schema.load(schemas=[schema], wait_until_converged=True)

    first_address = "192.0.2.10:9100"
    first = await client.create(
        kind="ExporterTarget", name="first", address=first_address
    )
    await first.save()
    root = await client.create(
        kind="ExporterDiscovery", name="prometheus", devices=[first.id]
    )
    await root.save()
    group = await client.create(
        kind="CoreStandardGroup", name="exporter-prometheus-sd", members=[root.id]
    )
    await group.save()

    repository_location = make_repository(infrahub_stack_directory, tmp_path)
    repository = await client.create(
        kind="CoreReadOnlyRepository",
        name="exporter-artifact-sd",
        location=repository_location,
        ref="main",
    )
    await repository.save()
    definition = await wait_for_node(
        client, "CoreArtifactDefinition", name__value="Exporter Prometheus SD"
    )

    async with httpx.AsyncClient(
        base_url=address, headers={"X-INFRAHUB-KEY": token}, timeout=15
    ) as http:
        generated = await http.post(f"/api/artifact/generate/{definition.id}")
        assert generated.status_code == 200, generated.text
        artifact_id = await wait_for_artifact(http, client, root.id, [first_address])
        container_id, prometheus_url = start_prometheus(
            tmp_path, address, token, artifact_id
        )
        try:
            await wait_for_prometheus(prometheus_url, [first_address])

            second_address = "192.0.2.11:9100"
            branch_name = f"exporter-sd-{uuid.uuid4().hex[:8]}"
            await client.branch.create(branch_name=branch_name, sync_with_git=False)
            second = await client.create(
                kind="ExporterTarget",
                name="second",
                address=second_address,
                branch=branch_name,
            )
            await second.save()
            on_branch = await client.get(
                kind="ExporterDiscovery", id=root.id, branch=branch_name
            )
            assert on_branch is not None
            devices = on_branch.devices
            assert isinstance(devices, RelationshipManager)
            await devices.fetch()
            devices.add(second.id)
            await on_branch.save()
            await client.branch.merge(branch_name=branch_name)

            updated_id = await wait_for_artifact(
                http, client, root.id, [first_address, second_address]
            )
            assert updated_id == artifact_id
            await wait_for_prometheus(prometheus_url, [first_address, second_address])

            removed_branch = f"exporter-sd-{uuid.uuid4().hex[:8]}"
            await client.branch.create(branch_name=removed_branch, sync_with_git=False)
            on_branch = await client.get(
                kind="ExporterDiscovery", id=root.id, branch=removed_branch
            )
            assert on_branch is not None
            devices = on_branch.devices
            assert isinstance(devices, RelationshipManager)
            await devices.fetch()
            devices.remove(second.id)
            await on_branch.save()
            await client.branch.merge(branch_name=removed_branch)

            removed_id = await wait_for_artifact(http, client, root.id, [first_address])
            assert removed_id == artifact_id
            await wait_for_prometheus(prometheus_url, [first_address])
        finally:
            subprocess.run(
                ["docker", "stop", container_id], capture_output=True, timeout=30
            )
