import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx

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


def device_client(name: str) -> Mock:
    node = Mock(id=f"{name}-id", spec=["id", "name", "get_human_friendly_id_as_string"])
    node.name = Mock(value=name)
    node.get_human_friendly_id_as_string.return_value = f"InfraDevice__{name}"
    client = Mock()
    client.all = AsyncMock(return_value=[node])
    return client


def make_app(client: Any, **prometheus: Any) -> ExporterApp:
    return ExporterApp(
        settings=SidecarSettings(
            infrahub=InfrahubConfig(token="test"),
            exporters=ExportersConfig(
                prometheus=PrometheusConfig(enabled=True, **prometheus)
            ),
            metrics=MetricsConfig(
                kind=[MetricsKind(kind="InfraDevice", include=["name"])]
            ),
        ),
        client=client,
    )


async def get(app: ExporterApp, path: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.http), base_url="http://test"
    ) as http:
        return await http.get(path)


class ExporterAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_health(self) -> None:
        response = await get(make_app(Mock()), "/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "OK")

    async def test_metrics_endpoint_serves_info_and_process_metrics(self) -> None:
        app = make_app(device_client("router"))
        await app.metrics.poll_once()

        text = (await get(app, "/metrics")).text

        self.assertIn('name="router"', text)
        self.assertIn("python_info", text)
        self.assertIn("python_gc_objects_collected_total", text)

    async def test_metrics_served_at_configured_path(self) -> None:
        app = make_app(device_client("router"), metrics_path="/custom-metrics")
        await app.metrics.poll_once()

        self.assertIn('name="router"', (await get(app, "/custom-metrics")).text)
        self.assertEqual((await get(app, "/metrics")).status_code, 404)

    async def test_two_apps_do_not_share_metrics(self) -> None:
        first = make_app(device_client("router"))
        second = make_app(device_client("switch"))
        await first.metrics.poll_once()
        await second.metrics.poll_once()

        first_text = (await get(first, "/metrics")).text
        second_text = (await get(second, "/metrics")).text

        self.assertIn('name="router"', first_text)
        self.assertNotIn('name="switch"', first_text)
        self.assertIn('name="switch"', second_text)
        self.assertNotIn('name="router"', second_text)

    async def test_info_metrics_absent_when_prometheus_export_is_disabled(
        self,
    ) -> None:
        app = ExporterApp(
            settings=SidecarSettings(
                infrahub=InfrahubConfig(token="test"),
                metrics=MetricsConfig(kind=[MetricsKind(kind="InfraDevice")]),
            ),
            client=device_client("router"),
        )
        await app.metrics.poll_once()

        response = await get(app, "/metrics")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("infrahub_infradevice_info", response.text)


class ExporterStatusMetricsTests(unittest.IsolatedAsyncioTestCase):
    POLL = "infrahub_exporter_poll_last_success_timestamp_seconds"
    SD = "infrahub_exporter_sd_last_success_timestamp_seconds"

    async def test_status_metrics_are_off_by_default(self) -> None:
        app = make_app(device_client("router"))
        await app.metrics.poll_once()

        text = (await get(app, "/metrics")).text

        self.assertNotIn(self.POLL, text)
        self.assertNotIn(self.SD, text)

    async def test_poll_timestamp_moves_only_on_success(self) -> None:
        client = device_client("router")
        app = make_app(client, exporter_metrics=True)

        self.assertNotIn(
            f'{self.POLL}{{kind="InfraDevice"}}', (await get(app, "/metrics")).text
        )

        await app.metrics.poll_once()
        first = app.metrics.last_poll_success("InfraDevice")
        assert first is not None
        self.assertIn(
            f'{self.POLL}{{kind="InfraDevice"}}', (await get(app, "/metrics")).text
        )

        client.all.side_effect = RuntimeError("Infrahub unavailable")
        await app.metrics.poll_once()
        self.assertEqual(app.metrics.last_poll_success("InfraDevice"), first)

    async def test_sd_timestamp_after_a_successful_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            query_file = Path(directory) / "devices.gql"
            query_file.write_text("query { InfraDevice { edges { node { id } } } }")
            query = ServiceDiscoveryQuery(file_path=str(query_file), target_field="id")
            client = Mock()
            client.execute_graphql = AsyncMock(
                return_value={"InfraDevice": {"edges": []}}
            )
            app = ExporterApp(
                settings=SidecarSettings(
                    infrahub=InfrahubConfig(token="test"),
                    exporters=ExportersConfig(
                        prometheus=PrometheusConfig(enabled=True, exporter_metrics=True)
                    ),
                    service_discovery=ServiceDiscoveryConfig(
                        enabled=True, queries=[query]
                    ),
                ),
                client=client,
            )

            self.assertNotIn(
                f'{self.SD}{{query="devices"}}', (await get(app, "/metrics")).text
            )
            await get(app, "/sd/devices")
            self.assertIn(
                f'{self.SD}{{query="devices"}}', (await get(app, "/metrics")).text
            )

    async def test_configured_query_name_sets_endpoint_and_status_label(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            query_file = Path(directory) / "devices.gql"
            query_file.write_text("query { InfraDevice { edges { node { id } } } }")
            query = ServiceDiscoveryQuery(
                file_path=str(query_file), target_field="id", name="routers"
            )
            client = Mock()
            client.execute_graphql = AsyncMock(
                return_value={"InfraDevice": {"edges": [{"node": {"id": "r1"}}]}}
            )
            app = ExporterApp(
                settings=SidecarSettings(
                    infrahub=InfrahubConfig(token="test"),
                    exporters=ExportersConfig(
                        prometheus=PrometheusConfig(enabled=True, exporter_metrics=True)
                    ),
                    service_discovery=ServiceDiscoveryConfig(
                        enabled=True, queries=[query]
                    ),
                ),
                client=client,
            )

            self.assertEqual((await get(app, "/sd/devices")).status_code, 404)
            response = await get(app, "/sd/routers")
            self.assertEqual(response.json()[0]["targets"], ["r1"])
            self.assertIn(
                f'{self.SD}{{query="routers"}}', (await get(app, "/metrics")).text
            )

    async def test_query_name_with_a_space_is_served_url_encoded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            query_file = Path(directory) / "my devices.gql"
            query_file.write_text("query { InfraDevice { edges { node { id } } } }")
            query = ServiceDiscoveryQuery(file_path=str(query_file), target_field="id")
            client = Mock()
            client.execute_graphql = AsyncMock(
                return_value={"InfraDevice": {"edges": [{"node": {"id": "r1"}}]}}
            )
            app = ExporterApp(
                settings=SidecarSettings(
                    infrahub=InfrahubConfig(token="test"),
                    service_discovery=ServiceDiscoveryConfig(
                        enabled=True, queries=[query]
                    ),
                ),
                client=client,
            )

            response = await get(app, "/sd/my%20devices")
            self.assertEqual(response.json()[0]["targets"], ["r1"])
