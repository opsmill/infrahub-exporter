import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from infrahub_exporter.config import (
    MetricsConfig,
    MetricsKind,
    PrometheusConfig,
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
        for path in ("metrics", "/", "/sd", "/sd/devices"):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                PrometheusConfig(metrics_path=path)
