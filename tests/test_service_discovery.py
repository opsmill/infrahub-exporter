import asyncio
import os
import tempfile
import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx

from infrahub_exporter.config import (
    InfrahubConfig,
    ServiceDiscoveryConfig,
    ServiceDiscoveryQuery,
    SidecarSettings,
)
from infrahub_exporter.main import ExporterApp
from infrahub_exporter.service_discovery import (
    ServiceDiscoveryManager,
    QueryFileError,
    TargetsUnavailable,
)
from infrahub_exporter import service_discovery

QUERY = "query Devices { InfraDevice { edges { node { id address { value } } } } }"


def devices_response(*addresses: str) -> dict[str, Any]:
    return {
        "InfraDevice": {
            "edges": [
                {"node": {"id": f"device-{i}", "address": {"value": address}}}
                for i, address in enumerate(addresses)
            ]
        }
    }


def target_groups(*addresses: str) -> list[dict[str, Any]]:
    return [
        {
            "targets": [address],
            "labels": {
                "__meta_infrahub_id": f"device-{i}",
                "__meta_infrahub_kind": "InfraDevice",
            },
        }
        for i, address in enumerate(addresses)
    ]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@contextmanager
def discovery_query(
    refresh_interval_seconds: int = 60,
) -> Iterator[ServiceDiscoveryQuery]:
    with tempfile.TemporaryDirectory() as directory:
        query_file = Path(directory) / "devices.gql"
        query_file.write_text(QUERY)
        yield ServiceDiscoveryQuery(
            file_path=str(query_file),
            target_field="address.value",
            refresh_interval_seconds=refresh_interval_seconds,
        )


class ServiceDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        # Replace only the module's reference to `time`; patching
        # `time.monotonic` itself would also change the event loop's clock.
        patcher = patch(
            "infrahub_exporter.service_discovery.time",
            Mock(monotonic=self.clock, time=time.time),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def manager(self, *responses: object) -> tuple[ServiceDiscoveryManager, Mock]:
        client = Mock()
        client.execute_graphql = AsyncMock(side_effect=list(responses))
        return ServiceDiscoveryManager(client=client), client

    async def test_attribute_without_value_gives_no_target_or_label(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            query_file = Path(directory) / "devices.gql"
            query_file.write_text(QUERY)
            query = ServiceDiscoveryQuery(
                file_path=str(query_file),
                target_field="address",
                label_mappings={"role": "role", "tags": "tags[]"},
            )
            node: dict[str, Any] = {
                "id": "device-0",
                "address": {"value": "10.0.0.1"},
                "role": {"value": None},
                "tags": [{"value": None}, {"value": "prod"}],
            }
            empty = {"id": "device-1", "address": {"value": None}}
            manager, _ = self.manager(
                {"InfraDevice": {"edges": [{"node": node}, {"node": empty}]}}
            )

            targets = await manager.get_targets(query)

        self.assertEqual(
            targets,
            [
                {
                    "targets": ["10.0.0.1"],
                    "labels": {
                        "tags": "prod",
                        "__meta_infrahub_id": "device-0",
                        "__meta_infrahub_kind": "InfraDevice",
                    },
                }
            ],
        )

    async def test_simultaneous_requests_share_one_graphql_fetch(self) -> None:
        with discovery_query() as query:
            started = asyncio.Event()
            release = asyncio.Event()

            async def execute_graphql(**kwargs: object) -> dict[str, Any]:
                started.set()
                await release.wait()
                return devices_response("192.0.2.1")

            client = Mock()
            client.execute_graphql = AsyncMock(side_effect=execute_graphql)
            manager = ServiceDiscoveryManager(client=client)

            first = asyncio.create_task(manager.get_targets(query))
            await started.wait()
            second = asyncio.create_task(manager.get_targets(query))
            release.set()
            targets_a, targets_b = await asyncio.gather(first, second)

            self.assertEqual(targets_a, targets_b)
            self.assertEqual(targets_a, target_groups("192.0.2.1"))
            client.execute_graphql.assert_awaited_once_with(query=QUERY)

    async def test_simultaneous_requests_share_one_failed_fetch(self) -> None:
        with discovery_query() as query:
            started = asyncio.Event()
            release = asyncio.Event()

            async def execute_graphql(**kwargs: object) -> dict[str, Any]:
                started.set()
                await release.wait()
                raise RuntimeError("Infrahub unavailable")

            client = Mock()
            client.execute_graphql = AsyncMock(side_effect=execute_graphql)
            manager = ServiceDiscoveryManager(client=client)

            first = asyncio.create_task(manager.get_targets(query))
            await started.wait()
            second = asyncio.create_task(manager.get_targets(query))
            release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)

            self.assertTrue(all(isinstance(r, TargetsUnavailable) for r in results))
            client.execute_graphql.assert_awaited_once()

    async def test_failure_after_success_serves_last_good_target_groups(
        self,
    ) -> None:
        with discovery_query(refresh_interval_seconds=60) as query:
            manager, client = self.manager(
                devices_response("192.0.2.1"), RuntimeError("Infrahub unavailable")
            )
            self.assertEqual(
                await manager.get_targets(query), target_groups("192.0.2.1")
            )

            self.clock.now += 3600
            self.assertEqual(
                await manager.get_targets(query), target_groups("192.0.2.1")
            )
            self.assertEqual(client.execute_graphql.await_count, 2)

    async def test_failure_before_any_success_raises_targets_unavailable(
        self,
    ) -> None:
        with discovery_query() as query:
            manager, _ = self.manager(RuntimeError("Infrahub unavailable"))
            with self.assertRaises(TargetsUnavailable):
                await manager.get_targets(query)

    async def test_unreadable_query_file_raises_targets_unavailable(self) -> None:
        query = ServiceDiscoveryQuery(
            file_path="/nonexistent/devices.gql", target_field="address.value"
        )
        manager, client = self.manager()
        with self.assertRaises(TargetsUnavailable):
            await manager.get_targets(query)
        client.execute_graphql.assert_not_awaited()

    async def test_failure_is_not_cached(self) -> None:
        with discovery_query(refresh_interval_seconds=60) as query:
            manager, client = self.manager(
                RuntimeError("Infrahub unavailable"), devices_response("192.0.2.1")
            )
            with self.assertRaises(TargetsUnavailable):
                await manager.get_targets(query)

            # Same instant: a failure must not hold back the next attempt.
            self.assertEqual(
                await manager.get_targets(query), target_groups("192.0.2.1")
            )
            self.assertEqual(client.execute_graphql.await_count, 2)

    async def test_unexpected_response_shape_counts_as_failure(self) -> None:
        with discovery_query() as query:
            manager, _ = self.manager(
                devices_response("192.0.2.1"),
                {"InfraDevice": {"edges": ["not-an-edge"]}},
            )
            first = await manager.get_targets(query)

            self.clock.now += 3600
            self.assertEqual(await manager.get_targets(query), first)

    async def test_response_without_edges_keeps_last_good_target_groups(
        self,
    ) -> None:
        with discovery_query() as query:
            manager, _ = self.manager(
                devices_response("192.0.2.1"), {"InfraDevice": {"count": 0}}
            )
            first = await manager.get_targets(query)

            self.clock.now += 3600
            self.assertEqual(await manager.get_targets(query), first)

    async def test_response_without_edges_before_any_success_is_unavailable(
        self,
    ) -> None:
        with discovery_query() as query:
            manager, _ = self.manager({"InfraDevice": {"count": 0}})
            with self.assertRaises(TargetsUnavailable):
                await manager.get_targets(query)

    async def test_zero_matching_nodes_is_a_success(self) -> None:
        with discovery_query(refresh_interval_seconds=60) as query:
            manager, client = self.manager(
                devices_response("192.0.2.1"), devices_response()
            )
            await manager.get_targets(query)

            self.clock.now += 3600
            self.assertEqual(await manager.get_targets(query), [])
            # The empty result is cached like any success.
            self.assertEqual(await manager.get_targets(query), [])
            self.assertEqual(client.execute_graphql.await_count, 2)


class QueryFileTests(unittest.IsolatedAsyncioTestCase):
    """When the exporter reads the query file of a discovery query."""

    def setUp(self) -> None:
        self.clock = Clock()
        patcher = patch(
            "infrahub_exporter.service_discovery.time",
            Mock(monotonic=self.clock, time=time.time),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "devices.gql"
        self.path.write_text(QUERY)
        self.query = ServiceDiscoveryQuery(
            file_path=str(self.path), target_field="address.value"
        )
        self.client = Mock()
        self.client.execute_graphql = AsyncMock(
            return_value=devices_response("10.0.0.1")
        )
        self.manager = ServiceDiscoveryManager(client=self.client)

    async def refresh(self) -> str:
        """Refresh the query and return the query text sent to Infrahub."""
        self.client.execute_graphql.reset_mock()
        self.clock.now += self.query.refresh_interval_seconds
        await self.manager.get_targets(self.query)
        return str(self.client.execute_graphql.await_args.kwargs["query"])

    def rewrite(self, text: str, keep_version: bool = False) -> None:
        stat = self.path.stat()
        self.path.write_text(text)
        if keep_version:
            os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        else:
            os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))

    def test_unreadable_file_of_the_only_query_raises_query_file_error(self) -> None:
        self.path.unlink()
        with self.assertRaises(QueryFileError) as ctx:
            self.manager.load([self.query])
        self.assertIn(str(self.path), str(ctx.exception))

    def test_no_readable_file_among_several_queries_raises(self) -> None:
        self.path.unlink()
        other = ServiceDiscoveryQuery(
            file_path=str(self.path.with_name("sites.gql")), target_field="id"
        )
        with self.assertRaises(QueryFileError) as ctx:
            self.manager.load([self.query, other])
        self.assertEqual(len(ctx.exception.errors), 2)

    async def test_unreadable_file_among_several_queries_is_unavailable(
        self,
    ) -> None:
        missing = ServiceDiscoveryQuery(
            file_path=str(self.path.with_name("sites.gql")),
            target_field="address.value",
        )
        with self.assertLogs("infrahub-sidecar", "ERROR") as logs:
            self.manager.load([self.query, missing])
        self.assertIn("sites.gql", logs.output[0])
        self.assertIn("HTTP 503", logs.output[0])

        self.assertEqual(
            await self.manager.get_targets(self.query), target_groups("10.0.0.1")
        )
        with self.assertRaises(TargetsUnavailable):
            await self.manager.get_targets(missing)

        # Once the file exists, the next refresh reads it.
        Path(missing.file_path).write_text(QUERY)
        self.assertEqual(
            await self.manager.get_targets(missing), target_groups("10.0.0.1")
        )

    def test_file_that_is_not_utf8_at_startup_raises_query_file_error(self) -> None:
        self.path.write_bytes(b"query \xff")
        with self.assertRaises(QueryFileError):
            self.manager.load([self.query])

    async def test_changed_file_that_is_not_utf8_keeps_the_version_read_before(
        self,
    ) -> None:
        self.manager.load([self.query])
        self.path.write_bytes(b"query \xff" + b" " * len(QUERY))
        with self.assertLogs("infrahub-sidecar", "WARNING") as logs:
            self.assertEqual(await self.refresh(), QUERY)
        self.assertIn("using the version read before", logs.output[0])

    async def test_unchanged_file_is_not_read_again(self) -> None:
        self.manager.load([self.query])
        # Same size and modification time: the file counts as unchanged.
        self.rewrite(QUERY.replace("Devices", "Changed"), keep_version=True)
        self.assertEqual(await self.refresh(), QUERY)

    async def test_changed_file_is_read_at_the_next_refresh(self) -> None:
        self.manager.load([self.query])
        self.rewrite("query Other { InfraDevice { edges { node { id } } } }")
        with self.assertLogs("infrahub-sidecar", "INFO") as logs:
            text = await self.refresh()
        self.assertIn("query Other", text)
        self.assertTrue(any("reloaded" in line for line in logs.output))

    async def test_removed_file_keeps_the_version_read_before(self) -> None:
        self.manager.load([self.query])
        self.path.unlink()
        with self.assertLogs("infrahub-sidecar", "WARNING") as logs:
            self.assertEqual(await self.refresh(), QUERY)
        self.assertIn("using the version read before", logs.output[0])


def meta(i: int, kind: str = "InfraDevice") -> dict[str, str]:
    return {"__meta_infrahub_id": f"device-{i}", "__meta_infrahub_kind": kind}


class TargetGroupConversionTests(unittest.IsolatedAsyncioTestCase):
    """How a GraphQL response becomes target groups, path by path."""

    async def convert(
        self, response: dict[str, Any], **query_fields: Any
    ) -> list[dict[str, Any]]:
        query = ServiceDiscoveryQuery(file_path="devices.gql", **query_fields)
        return service_discovery.target_groups(response, query)

    @staticmethod
    def devices(*nodes: dict[str, Any]) -> dict[str, Any]:
        return {"InfraDevice": {"edges": [{"node": node} for node in nodes]}}

    async def test_port_field_is_appended_to_the_target(self) -> None:
        targets = await self.convert(
            self.devices(
                {"id": "device-0", "address": {"value": "10.0.0.1"}, "port": 9100},
                {"id": "device-1", "address": {"value": "10.0.0.2"}},
            ),
            target_field="address.value",
            port_field="port",
        )
        self.assertEqual(
            targets,
            [
                {"targets": ["10.0.0.1:9100"], "labels": meta(0)},
                {"targets": ["10.0.0.2"], "labels": meta(1)},
            ],
        )

    async def test_node_without_target_is_left_out(self) -> None:
        targets = await self.convert(
            self.devices({"id": "device-0"}, {"id": "device-1", "address": "x"}),
            target_field="address",
        )
        self.assertEqual(targets, [{"targets": ["x"], "labels": meta(1)}])

    async def test_relationship_node_is_unwrapped_implicitly(self) -> None:
        site = {"node": {"name": {"value": "paris"}}}
        targets = await self.convert(
            self.devices({"id": "device-0", "address": "x", "site": site}),
            target_field="address",
            label_mappings={"short": "site.name.value", "long": "site.node.name"},
        )
        self.assertEqual(
            targets[0]["labels"], {"short": "paris", "long": "paris", **meta(0)}
        )

    async def test_relationship_without_peer_gives_no_label(self) -> None:
        targets = await self.convert(
            self.devices(
                {"id": "device-0", "address": "x", "site": {"node": None}},
                {"id": "device-1", "address": "y", "site": {"node": {"name": "lyon"}}},
            ),
            target_field="address",
            label_mappings={"short": "site.name", "tags": "site.tags[]"},
        )
        self.assertEqual(
            targets,
            [
                {"targets": ["x"], "labels": meta(0)},
                {"targets": ["y"], "labels": {"short": "lyon", **meta(1)}},
            ],
        )

    async def test_brackets_read_from_the_relationship_node(self) -> None:
        tags = {"edges": [{"node": {"name": {"value": "prod"}}}]}
        device = {"node": {"tags": tags}}
        targets = await self.convert(
            self.devices({"id": "device-0", "address": "x", "device": device}),
            target_field="address",
            label_mappings={"short": "device.tags[]", "long": "device.node.tags[]"},
        )
        self.assertEqual(
            targets[0]["labels"], {"short": "prod", "long": "prod", **meta(0)}
        )

    async def test_brackets_on_values_they_cannot_read_give_no_label(self) -> None:
        peers = {"edges": [{"node": None}, {"node": {"name": None}}, "x"]}
        targets = await self.convert(
            self.devices(
                {"id": "device-0", "address": "x", "ips": ["a"], "peers": peers}
            ),
            target_field="address",
            label_mappings={"ips": "ips.x[]", "peers": "peers[]"},
        )
        self.assertEqual(targets, [{"targets": ["x"], "labels": meta(0)}])

    async def test_node_without_value_is_left_out(self) -> None:
        response = {"InfraDevice": {"edges": [{"node": None}]}}
        targets = await self.convert(response, target_field="tags[]")
        self.assertEqual(targets, [])

    async def test_brackets_on_relationship_edges_read_peer_names(self) -> None:
        tags = {
            "edges": [
                {"node": {"name": {"value": "prod"}, "description": {"value": "d"}}},
                {"node": {"name": {"value": "edge"}}},
            ]
        }
        targets = await self.convert(
            self.devices({"id": "device-0", "address": "x", "tags": tags}),
            target_field="address",
            # A part after [] is ignored: both labels read the peer names.
            label_mappings={"tags": "tags[]", "desc": "tags[].description.value"},
        )
        self.assertEqual(
            targets[0]["labels"], {"tags": "prod,edge", "desc": "prod,edge", **meta(0)}
        )

    async def test_brackets_on_a_list_read_items_or_their_values(self) -> None:
        targets = await self.convert(
            self.devices(
                {
                    "id": "device-0",
                    "address": "x",
                    "plain": ["a", 1, True],
                    "attrs": [{"value": "b"}, {"other": "c"}],
                    "none": [],
                }
            ),
            target_field="address",
            label_mappings={"plain": "plain[]", "attrs": "attrs[]", "none": "none[]"},
        )
        self.assertEqual(
            targets[0]["labels"], {"plain": "a,1,True", "attrs": "b", **meta(0)}
        )

    async def test_response_without_edges_list_is_rejected(self) -> None:
        devices = {"edges": [{"node": {"id": "device-0", "address": "x"}}]}
        for response in (
            {},
            {"count": 3, "InfraDevice": devices},
            {"InfraSite": {"edges": None}, "InfraDevice": devices},
            {"InfraDevice": {"count": 1}},
        ):
            with self.subTest(response=response), self.assertRaises(ValueError):
                await self.convert(response, target_field="address")

    async def test_empty_edges_list_gives_no_target_groups(self) -> None:
        targets = await self.convert(
            {"InfraDevice": {"edges": []}}, target_field="address"
        )
        self.assertEqual(targets, [])

    async def test_every_block_with_edges_gives_target_groups(self) -> None:
        response = {
            "InfraDevice": {"edges": [{"node": {"id": "device-0", "address": "x"}}]},
            "InfraCircuit": {"edges": [{"node": {"id": "device-1", "address": "y"}}]},
        }
        targets = await self.convert(response, target_field="address")
        self.assertEqual(
            targets,
            [
                {"targets": ["x"], "labels": meta(0)},
                {"targets": ["y"], "labels": meta(1, "InfraCircuit")},
            ],
        )


class ServiceDiscoveryRouteTests(unittest.IsolatedAsyncioTestCase):
    async def request(
        self, client: Mock, query: ServiceDiscoveryQuery
    ) -> httpx.Response:
        app = ExporterApp(
            settings=SidecarSettings(
                infrahub=InfrahubConfig(token="test"),
                service_discovery=ServiceDiscoveryConfig(enabled=True, queries=[query]),
            ),
            client=client,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.http), base_url="http://test"
        ) as http:
            return await http.get(f"/sd/{query.name}")

    async def test_route_returns_503_when_no_target_groups_are_available(
        self,
    ) -> None:
        with discovery_query() as query:
            client = Mock()
            client.execute_graphql = AsyncMock(side_effect=RuntimeError("down"))
            response = await self.request(client, query)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.content, b"")

    async def test_request_body_does_not_replace_the_configured_query(
        self,
    ) -> None:
        with discovery_query() as query, tempfile.TemporaryDirectory() as directory:
            other_file = Path(directory) / "devices.gql"
            other_file.write_text("query Other { InfraSite { edges { node { id } } } }")
            client = Mock()
            client.execute_graphql = AsyncMock(
                return_value=devices_response("192.0.2.1")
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
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app.http), base_url="http://test"
            ) as http:
                response = await http.request(
                    "GET",
                    f"/sd/{query.name}",
                    json={"file_path": str(other_file), "target_field": "id"},
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), target_groups("192.0.2.1"))
            client.execute_graphql.assert_awaited_once_with(query=QUERY)

    async def test_route_returns_target_groups_with_refresh_header(self) -> None:
        with discovery_query(refresh_interval_seconds=30) as query:
            client = Mock()
            client.execute_graphql = AsyncMock(
                return_value=devices_response("192.0.2.1")
            )
            response = await self.request(client, query)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), target_groups("192.0.2.1"))
            self.assertEqual(
                response.headers["X-Prometheus-Refresh-Interval-Seconds"], "30"
            )
