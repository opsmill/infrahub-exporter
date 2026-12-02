import unittest
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

from infrahub_sdk import InfrahubClient
from infrahub_sdk.exceptions import FieldNotFoundError, SchemaNotFoundError
from infrahub_sdk.node.related_node import RelatedNode
from infrahub_sdk.node.relationship import RelationshipManager
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from prometheus_client import CollectorRegistry, generate_latest

from infrahub_exporter.config import (
    InfrahubConfig,
    MetricsConfig,
    MetricsKind,
    SidecarSettings,
)
from infrahub_exporter.metrics_exporter import (
    MetricsExporter,
    _OtlpCallback,
    _PrometheusCollector,
)


def make_exporter(client: Any, *kinds: MetricsKind) -> MetricsExporter:
    return MetricsExporter(
        client=cast(InfrahubClient, client),
        settings=SidecarSettings(
            infrahub=InfrahubConfig(token="test"),
            metrics=MetricsConfig(kind=list(kinds)),
        ),
    )


def device_node(**attributes: Any) -> Mock:
    node = Mock(id="device-id", spec=["id", "get_human_friendly_id_as_string"])
    node.get_human_friendly_id_as_string.return_value = "InfraDevice__router"
    for name, value in attributes.items():
        setattr(node, name, value)
    return node


class KindPollingTests(unittest.IsolatedAsyncioTestCase):
    async def test_selects_only_metric_fields_without_populating_sdk_store(
        self,
    ) -> None:
        class NewClient:
            def __init__(self) -> None:
                self.all_calls: list[dict[str, object]] = []
                self.filter_calls: list[dict[str, object]] = []

            async def all(
                self,
                *,
                kind: str,
                branch: str,
                only: list[str],
                populate_store: bool,
            ) -> list[object]:
                self.all_calls.append(
                    {
                        "kind": kind,
                        "branch": branch,
                        "only": only,
                        "populate_store": populate_store,
                    }
                )
                return []

            async def filters(
                self,
                *,
                kind: str,
                branch: str,
                only: list[str],
                populate_store: bool,
                **kwargs: object,
            ) -> list[object]:
                self.filter_calls.append(
                    {
                        "kind": kind,
                        "branch": branch,
                        "only": only,
                        "populate_store": populate_store,
                        **kwargs,
                    }
                )
                return []

        client = NewClient()
        await make_exporter(
            client, MetricsKind(kind="InfraDevice", include=["name", "site", "name"])
        ).poll_once()
        self.assertEqual(
            client.all_calls,
            [
                {
                    "kind": "InfraDevice",
                    "branch": "main",
                    "only": ["hfid", "name", "site"],
                    "populate_store": False,
                }
            ],
        )

        await make_exporter(
            client,
            MetricsKind(
                kind="InfraDevice",
                include=["name"],
                filters=[{"site__name__value": "paris"}],
            ),
        ).poll_once()
        self.assertEqual(
            client.filter_calls,
            [
                {
                    "kind": "InfraDevice",
                    "branch": "main",
                    "only": ["hfid", "name"],
                    "populate_store": False,
                    "site__name__value": "paris",
                }
            ],
        )

    async def test_relationship_labels_need_no_peer_queries(self) -> None:
        client = Mock()
        client.all = AsyncMock()
        kind = MetricsKind(kind="InfraDevice", include=["name", "site", "tags"])
        exporter = make_exporter(client, kind)

        site = RelatedNode(
            client=client,
            branch="main",
            schema=Mock(),
            data={
                "node": {"id": "site-id", "hfid": ["paris"], "__typename": "InfraSite"}
            },
        )
        tags = RelationshipManager(
            name="tags",
            client=client,
            node=Mock(),
            branch="main",
            schema=Mock(),
            data={
                "edges": [
                    {
                        "node": {
                            "id": "tag-id",
                            "hfid": ["prod"],
                            "__typename": "BuiltinTag",
                        }
                    },
                    {
                        "node": {
                            "id": "other-id",
                            "hfid": None,
                            "__typename": "BuiltinTag",
                        }
                    },
                ]
            },
        )
        node = Mock(id="device-id", site=site, tags=tags)
        node.name = Mock(value="router")
        node.get_human_friendly_id_as_string.return_value = "InfraDevice__router"
        client.all.return_value = [node]

        await exporter.poll_once()

        client.all.assert_awaited_once_with(
            kind="InfraDevice",
            only=["hfid", *kind.include],
            branch="main",
            populate_store=False,
        )
        self.assertEqual(
            exporter.label_rows("InfraDevice"),
            [
                {
                    "id": "device-id",
                    "hfid": "InfraDevice__router",
                    "name": "router",
                    "site": "InfraSite__paris",
                    "tags": "BuiltinTag__prod,other-id",
                }
            ],
        )

    async def test_no_rows_before_the_first_poll(self) -> None:
        kind = MetricsKind(kind="InfraDevice")
        exporter = make_exporter(Mock(), kind)
        self.assertIsNone(exporter.label_rows(kind.kind))

    async def test_failed_poll_keeps_last_successful_metrics(self) -> None:
        client = Mock()
        client.all = AsyncMock(
            side_effect=[[device_node()], RuntimeError("Infrahub unavailable"), []]
        )
        kind = MetricsKind(kind="InfraDevice")
        exporter = make_exporter(client, kind)

        await exporter.poll_once()
        previous = exporter.label_rows(kind.kind)
        assert previous is not None
        self.assertEqual(previous[0]["id"], "device-id")

        await exporter.poll_once()
        self.assertIs(exporter.label_rows(kind.kind), previous)

        await exporter.poll_once()
        self.assertEqual(exporter.label_rows(kind.kind), [])

    async def test_failed_poll_of_one_kind_does_not_stop_another(self) -> None:
        async def all_nodes(*, kind: str, **kwargs: object) -> list[object]:
            if kind == "InfraSite":
                raise RuntimeError("Infrahub unavailable")
            return [device_node()]

        client = Mock()
        client.all = AsyncMock(side_effect=all_nodes)
        exporter = make_exporter(
            client, MetricsKind(kind="InfraSite"), MetricsKind(kind="InfraDevice")
        )

        await exporter.poll_once()

        self.assertIsNone(exporter.label_rows("InfraSite"))
        self.assertEqual(len(exporter.label_rows("InfraDevice") or []), 1)

    async def test_missing_schema_keeps_previous_metrics(self) -> None:
        client = Mock()
        client.all = AsyncMock(
            side_effect=[[device_node()], SchemaNotFoundError(identifier="InfraDevice")]
        )
        kind = MetricsKind(kind="InfraDevice")
        exporter = make_exporter(client, kind)

        await exporter.poll_once()
        previous = exporter.label_rows(kind.kind)
        self.assertEqual(len(previous or []), 1)
        await exporter.poll_once()
        self.assertIs(exporter.label_rows(kind.kind), previous)

    async def test_missing_schema_is_not_a_successful_poll(self) -> None:
        client = Mock()
        client.all = AsyncMock(
            side_effect=[[device_node()], SchemaNotFoundError(identifier="InfraDevice")]
        )
        kind = MetricsKind(kind="InfraDevice")
        exporter = make_exporter(client, kind)

        await exporter.poll_once()
        polled_at = exporter.last_poll_success(kind.kind)
        self.assertIsNotNone(polled_at)
        await exporter.poll_once()
        self.assertEqual(exporter.last_poll_success(kind.kind), polled_at)

    async def test_misspelled_kind_has_no_successful_poll(self) -> None:
        client = Mock()
        client.all = AsyncMock(
            side_effect=SchemaNotFoundError(identifier="InfraDevise")
        )
        kind = MetricsKind(kind="InfraDevise")
        exporter = make_exporter(client, kind)

        await exporter.poll_once()

        self.assertIsNone(exporter.label_rows(kind.kind))
        self.assertIsNone(exporter.last_poll_success(kind.kind))

    async def test_unknown_include_field_keeps_other_labels(self) -> None:
        client = Mock()
        client.all = AsyncMock(
            side_effect=[
                FieldNotFoundError(kind="InfraDevice", field="typo"),
                [device_node(name=Mock(value="router"))],
            ]
        )
        kind = MetricsKind(kind="InfraDevice", include=["name", "typo"])
        exporter = make_exporter(client, kind)

        await exporter.poll_once()

        self.assertEqual(
            client.all.await_args_list[-1].kwargs["only"], ["hfid", "name"]
        )
        self.assertEqual(
            exporter.label_rows(kind.kind),
            [
                {
                    "id": "device-id",
                    "hfid": "InfraDevice__router",
                    "name": "router",
                    "typo": "",
                }
            ],
        )

    async def test_empty_result_gives_no_rows(self) -> None:
        client = Mock()
        client.all = AsyncMock(return_value=[])
        kind = MetricsKind(kind="InfraDevice", include=["name"])
        exporter = make_exporter(client, kind)

        await exporter.poll_once()

        self.assertEqual(exporter.label_rows(kind.kind), [])

    async def test_labels_keep_false_and_zero_values(self) -> None:
        client = Mock()
        node = Mock(id="device-id", display_label="router")
        node.enabled = Mock(value=False)
        node.priority = Mock(value=0)
        node.get_human_friendly_id_as_string.return_value = "InfraDevice__router"
        client.all = AsyncMock(return_value=[node])
        kind = MetricsKind(
            kind="InfraDevice",
            include=["enabled", "priority", "hfid", "display_label"],
        )
        exporter = make_exporter(client, kind)

        await exporter.poll_once()

        rows = exporter.label_rows(kind.kind)
        assert rows is not None
        self.assertEqual(rows[0]["enabled"], "False")
        self.assertEqual(rows[0]["priority"], "0")
        self.assertEqual(rows[0]["hfid"], "InfraDevice__router")
        self.assertEqual(rows[0]["display_label"], "router")


class ExportAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def polled_exporter(self) -> MetricsExporter:
        client = Mock()
        client.all = AsyncMock(return_value=[device_node(name=Mock(value="router"))])
        exporter = make_exporter(
            client, MetricsKind(kind="InfraDevice", include=["name"])
        )
        await exporter.poll_once()
        return exporter

    async def test_prometheus_exports_info_metric(self) -> None:
        registry = CollectorRegistry()
        registry.register(_PrometheusCollector(await self.polled_exporter()))

        text = generate_latest(registry).decode()

        self.assertIn(
            "# HELP infrahub_infradevice_info Info about Infrahub InfraDevice", text
        )
        self.assertIn(
            'infrahub_infradevice_info{hfid="InfraDevice__router",id="device-id",name="router"} 1.0',
            text,
        )

    async def test_prometheus_exports_nothing_before_the_first_poll(self) -> None:
        registry = CollectorRegistry()
        exporter = make_exporter(Mock(), MetricsKind(kind="InfraDevice"))
        registry.register(_PrometheusCollector(exporter))

        self.assertNotIn(
            "infrahub_infradevice_info", generate_latest(registry).decode()
        )

    async def test_otlp_exports_info_metric(self) -> None:
        exporter = await self.polled_exporter()
        reader = InMemoryMetricReader()
        meter = MeterProvider(metric_readers=[reader]).get_meter("test")
        callback = _OtlpCallback(exporter, exporter.settings.metrics.kind[0])
        meter.create_observable_gauge(name=callback.metric.name, callbacks=[callback])

        data = reader.get_metrics_data()
        assert data is not None
        metric = data.resource_metrics[0].scope_metrics[0].metrics[0]
        point = cast(NumberDataPoint, list(metric.data.data_points)[0])

        self.assertEqual(metric.name, "infrahub_infradevice_info")
        self.assertEqual(point.value, 1)
        self.assertEqual(
            dict(point.attributes or {}),
            {"id": "device-id", "hfid": "InfraDevice__router", "name": "router"},
        )

    async def test_two_exporters_send_otlp_metrics_through_their_own_reader(
        self,
    ) -> None:
        readers: list[InMemoryMetricReader] = []

        def new_reader(otlp_exporter: object) -> InMemoryMetricReader:
            readers.append(InMemoryMetricReader())
            return readers[-1]

        with (
            patch("infrahub_exporter.metrics_exporter.OTLPMetricExporter"),
            patch(
                "infrahub_exporter.metrics_exporter.PeriodicExportingMetricReader",
                side_effect=new_reader,
            ),
        ):
            await (await self.polled_exporter()).start_otlp()
            await (await self.polled_exporter()).start_otlp()

        for reader in readers:
            data = reader.get_metrics_data()
            assert data is not None
            metrics = data.resource_metrics[0].scope_metrics[0].metrics
            self.assertEqual([m.name for m in metrics], ["infrahub_infradevice_info"])

    def test_otlp_callback_before_first_successful_poll(self) -> None:
        kind = MetricsKind(kind="InfraDevice")
        exporter = make_exporter(Mock(), kind)

        self.assertEqual(list(_OtlpCallback(exporter, kind)(None)), [])
