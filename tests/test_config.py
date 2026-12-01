import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from infrahub_exporter.config import (
    MetricsConfig,
    MetricsKind,
    PrometheusConfig,
    ServiceDiscoveryConfig,
    ServiceDiscoveryQuery,
    SidecarSettings,
)


class MetricsConfigTests(unittest.TestCase):
    def test_rejects_a_kind_listed_twice(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            MetricsConfig(
                kind=[
                    MetricsKind(kind="InfraDevice", include=["name"]),
                    MetricsKind(kind="InfraSite"),
                    MetricsKind(
                        kind="InfraDevice", filters=[{"status__value": "active"}]
                    ),
                ]
            )
        self.assertIn("duplicated: InfraDevice", str(ctx.exception))

    def test_accepts_distinct_kinds(self) -> None:
        config = MetricsConfig(
            kind=[MetricsKind(kind="InfraDevice"), MetricsKind(kind="InfraSite")]
        )
        self.assertEqual([k.kind for k in config.kind], ["InfraDevice", "InfraSite"])

    def test_config_file_with_duplicate_kind_does_not_load(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yml"
            path.write_text(
                "infrahub:\n"
                "  token: placeholder\n"
                "metrics:\n"
                "  kind:\n"
                "    - kind: InfraDevice\n"
                "    - kind: InfraDevice\n"
            )
            with self.assertRaises(ValidationError):
                SidecarSettings.load(str(path))


class PrometheusConfigTests(unittest.TestCase):
    def test_accepts_a_custom_metrics_path(self) -> None:
        self.assertEqual(
            PrometheusConfig(metrics_path="/custom").metrics_path, "/custom"
        )

    def test_rejects_metrics_paths_that_cannot_be_reached(self) -> None:
        for path in (
            "metrics",
            "/",
            "/sd",
            "/sd/devices",
            "/docs",
            "/docs/oauth2-redirect",
            "/redoc",
            "/openapi.json",
            "/metrics?format=text",
            "/metrics#main",
            "/{rest:path}",
            "/metrics\n",
        ):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                PrometheusConfig(metrics_path=path)


class ServiceDiscoveryConfigTests(unittest.TestCase):
    def test_rejects_two_queries_with_the_same_file_name(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            ServiceDiscoveryConfig(
                queries=[
                    ServiceDiscoveryQuery(
                        file_path="site-a/devices.gql", target_field="name.value"
                    ),
                    ServiceDiscoveryQuery(
                        file_path="site-b/devices.gql", target_field="name.value"
                    ),
                ]
            )
        self.assertIn("duplicated: devices", str(ctx.exception))

    def test_accepts_queries_with_distinct_file_names(self) -> None:
        config = ServiceDiscoveryConfig(
            queries=[
                ServiceDiscoveryQuery(
                    file_path="queries/devices.gql", target_field="name.value"
                ),
                ServiceDiscoveryQuery(
                    file_path="queries/sites.gql", target_field="name.value"
                ),
            ]
        )
        self.assertEqual([q.name for q in config.queries], ["devices", "sites"])

    def test_two_queries_with_the_same_configured_name_are_rejected(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            ServiceDiscoveryConfig(
                queries=[
                    query(file_path="devices.gql", name="all"),
                    query(file_path="sites.gql", name="all"),
                ]
            )
        self.assertIn("duplicated: all", str(ctx.exception))

    def test_a_configured_name_separates_files_with_the_same_name(self) -> None:
        config = ServiceDiscoveryConfig(
            queries=[
                query(file_path="site-a/devices.gql", name="devices-a"),
                query(file_path="site-b/devices.gql"),
            ]
        )
        self.assertEqual([q.name for q in config.queries], ["devices-a", "devices"])


def query(**fields: object) -> ServiceDiscoveryQuery:
    return ServiceDiscoveryQuery.model_validate({"target_field": "address", **fields})


class DiscoveryQueryNameTests(unittest.TestCase):
    def test_name_defaults_to_the_file_name_up_to_its_first_dot(self) -> None:
        for file_path, name in (
            ("queries/devices.gql", "devices"),
            ("devices.v2.gql", "devices"),
            ("queries/core-routers", "core-routers"),
        ):
            with self.subTest(file_path=file_path):
                self.assertEqual(query(file_path=file_path).name, name)

    def test_name_without_value_uses_the_file_name(self) -> None:
        self.assertEqual(query(file_path="devices.gql", name=None).name, "devices")

    def test_configured_name_is_used(self) -> None:
        self.assertEqual(query(file_path="devices.gql", name="routers").name, "routers")

    def test_name_that_cannot_be_an_endpoint_path_is_rejected(self) -> None:
        for fields in (
            {"file_path": "queries/.devices.gql"},
            {"file_path": "devices.gql", "name": "a/b"},
            {"file_path": "devices.gql", "name": "a?b"},
            {"file_path": "devices.gql", "name": "a#b"},
            {"file_path": "devices.gql", "name": "a{b}"},
            {"file_path": "devices.gql", "name": "devices\n"},
        ):
            with self.subTest(**fields), self.assertRaises(ValidationError) as ctx:
                query(**fields)
            self.assertIn("Set 'name' for this query", str(ctx.exception))

    def test_unusual_name_is_accepted_with_a_warning(self) -> None:
        for file_path, name in (
            ("queries/my devices.gql", "my devices"),
            ("queries/café.gql", "café"),
        ):
            with self.subTest(file_path=file_path):
                with self.assertLogs("infrahub-sidecar", "WARNING") as logs:
                    self.assertEqual(query(file_path=file_path).name, name)
                self.assertIn("URL-encoded", logs.output[0])

    def test_unknown_key_is_ignored_with_a_warning(self) -> None:
        with self.assertLogs("infrahub-sidecar", "WARNING") as logs:
            query(file_path="devices.gql", label_mapings={"a": "b"})
        self.assertIn("unknown keys label_mapings have no effect", logs.output[0])

    def test_unknown_key_that_is_not_text_is_ignored_with_a_warning(self) -> None:
        # YAML reads `on:` and `2:` as a boolean and an integer.
        with self.assertLogs("infrahub-sidecar", "WARNING") as logs:
            config = ServiceDiscoveryQuery.model_validate(
                {"file_path": "devices.gql", "target_field": "a", True: "x", 2: "y"}
            )
        self.assertEqual(config.name, "devices")
        self.assertIn("unknown keys 2, True have no effect", logs.output[0])

    def test_endpoint_path_is_accepted_with_a_warning(self) -> None:
        with self.assertLogs("infrahub-sidecar", "WARNING") as logs:
            config = query(file_path="devices.gql", endpoint_path="other")
        self.assertEqual(config.name, "devices")
        self.assertIn("endpoint_path has no effect", logs.output[0])


class FieldPathTests(unittest.TestCase):
    def test_paths_that_can_never_match_are_rejected(self) -> None:
        for path in ("", "a..b", ".a", "a.", "[]", "tags[]x", "a.b]"):
            for key in ("target_field", "port_field", "label_mappings"):
                if key == "port_field" and not path:
                    continue
                value: object = {"label": path} if key == "label_mappings" else path
                with self.subTest(path=path, key=key):
                    with self.assertRaises(ValidationError):
                        query(file_path="devices.gql", **{key: value})

    def test_empty_port_field_means_no_port(self) -> None:
        self.assertIsNone(query(file_path="devices.gql", port_field="").port_field)

    def test_valid_paths_are_accepted(self) -> None:
        config = query(
            file_path="devices.gql",
            target_field="primary_address.node.address.ip",
            port_field="port.value",
            label_mappings={"tags": "tags[]", "site": "site.name.value"},
        )
        self.assertEqual(config.label_mappings["tags"], "tags[]")

    def test_part_after_brackets_is_accepted_with_a_warning(self) -> None:
        with self.assertLogs("infrahub-sidecar", "WARNING") as logs:
            query(file_path="devices.gql", label_mappings={"d": "tags[].description"})
        self.assertIn("'description' after 'tags[]' is ignored", logs.output[0])
