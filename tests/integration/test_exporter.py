"""Exporter behavior against a real Infrahub started by testcontainers."""

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast

import httpx
import pytest
from infrahub_sdk import InfrahubClient
from infrahub_sdk.node.attribute import Attribute

from infrahub_exporter.config import (
    ExportersConfig,
    InfrahubConfig,
    MetricsConfig,
    MetricsKind,
    PrometheusConfig,
    ServiceDiscoveryConfig,
    ServiceDiscoveryQuery,
    SidecarSettings,
)
from infrahub_exporter.main import ExporterApp
from infrahub_exporter.metrics_exporter import MetricsExporter


@pytest.fixture
async def test_branch(client: InfrahubClient) -> AsyncIterator[str]:
    name = f"exporter-test-{uuid.uuid4().hex[:8]}"
    await client.branch.create(branch_name=name, sync_with_git=False)
    try:
        yield name
    finally:
        await client.branch.delete(branch_name=name)


@pytest.mark.integration
class TestExporterIntegration:
    async def test_relationship_labels_use_peer_hfids(
        self, client: InfrahubClient, test_branch: str
    ) -> None:
        tag_name = f"exporter-peer-{uuid.uuid4().hex[:8]}"
        group_name = f"exporter-group-{uuid.uuid4().hex[:8]}"
        tag = await client.create(kind="BuiltinTag", name=tag_name, branch=test_branch)
        await tag.save()
        group = await client.create(
            kind="CoreStandardGroup",
            name=group_name,
            members=[tag.id],
            branch=test_branch,
        )
        await group.save()

        kind = MetricsKind(
            kind="CoreStandardGroup",
            include=["members"],
            filters=[{"name__value": group_name}],
        )
        exporter = MetricsExporter(
            client=client,
            settings=SidecarSettings(
                infrahub=InfrahubConfig(token="test", branch=test_branch),
                metrics=MetricsConfig(kind=[kind]),
            ),
        )
        await exporter.poll_once()

        rows = exporter.label_rows(kind.kind) or []
        assert len(rows) == 1
        assert rows[0]["members"] == f"BuiltinTag__{tag_name}"

    async def test_metric_endpoint_tracks_changes(
        self, client: InfrahubClient, test_branch: str
    ) -> None:
        name = f"exporter-{uuid.uuid4().hex[:8]}"
        tag = await client.create(kind="BuiltinTag", name=name, branch=test_branch)
        await tag.save()

        kind = MetricsKind(kind="BuiltinTag", include=["name"])
        settings = SidecarSettings(
            infrahub=InfrahubConfig(token="test", branch=test_branch),
            exporters=ExportersConfig(prometheus=PrometheusConfig(enabled=True)),
            metrics=MetricsConfig(kind=[kind]),
        )
        app = ExporterApp(settings=settings, client=client)
        await app.metrics.poll_once()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.http), base_url="http://test"
        ) as http:
            response = await http.get("/metrics")
            assert response.status_code == 200
            assert f'id="{tag.id}"' in response.text
            assert f'name="{name}"' in response.text

            renamed = f"{name}-renamed"
            cast(Attribute, tag.name).value = renamed
            await tag.save()
            await app.metrics.poll_once()
            response = await http.get("/metrics")
            assert f'id="{tag.id}"' in response.text
            assert f'name="{renamed}"' in response.text
            assert f'name="{name}"' not in response.text

            await client.delete(kind="BuiltinTag", id=tag.id, branch=test_branch)
            await app.metrics.poll_once()
            response = await http.get("/metrics")
            assert f'id="{tag.id}"' not in response.text

    async def test_service_discovery_endpoint_refreshes(
        self, client: InfrahubClient, test_branch: str, tmp_path: Path
    ) -> None:
        name = f"exporter-target-{uuid.uuid4().hex[:8]}.example"
        tag = await client.create(kind="BuiltinTag", name=name, branch=test_branch)
        await tag.save()

        query_file = tmp_path / "targets.gql"
        query_file.write_text(
            f'query Targets {{ BuiltinTag(name__value: "{name}") '
            "{ edges { node { id name { value } } } } }",
            encoding="utf-8",
        )
        query = ServiceDiscoveryQuery(
            file_path=str(query_file),
            target_field="name.value",
            refresh_interval_seconds=60,
        )
        app = ExporterApp(
            settings=SidecarSettings(
                infrahub=InfrahubConfig(token="test", branch=test_branch),
                service_discovery=ServiceDiscoveryConfig(enabled=True, queries=[query]),
            ),
            client=client.clone(branch=test_branch),
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.http), base_url="http://test"
        ) as http:
            first = await http.get("/sd/targets")
            assert first.status_code == 200
            assert first.json() == [
                {
                    "targets": [name],
                    "labels": {
                        "__meta_infrahub_id": tag.id,
                        "__meta_infrahub_kind": "BuiltinTag",
                    },
                }
            ]

            cast(Attribute, tag.name).value = f"{name}-renamed"
            await tag.save()
            cached = await http.get("/sd/targets")
            assert cached.json() == first.json()

            # Expire the cache entry instead of sleeping, so a slow save on a
            # CI runner cannot expire it before the cached request above.
            assert app.sd_manager is not None
            app.sd_manager._cache["targets"].timestamp -= query.refresh_interval_seconds
            refreshed = await http.get("/sd/targets")
            assert refreshed.status_code == 200
            assert refreshed.json() == []
