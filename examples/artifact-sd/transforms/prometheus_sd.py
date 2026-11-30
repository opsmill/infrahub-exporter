"""Render one Infrahub artifact as a Prometheus HTTP SD response."""

import json
from typing import Any

from infrahub_sdk.transforms import InfrahubTransform


class PrometheusServiceDiscovery(InfrahubTransform):
    query = "exporter_prometheus_sd"

    async def transform(self, data: dict[str, Any]) -> str:
        root = data["ExporterDiscovery"]["edges"][0]["node"]
        targets = [
            {
                "targets": [edge["node"]["address"]["value"]],
                "labels": {
                    "device": edge["node"]["name"]["value"],
                    "__meta_infrahub_id": edge["node"]["id"],
                    "__meta_infrahub_kind": "ExporterTarget",
                },
            }
            for edge in root["devices"]["edges"]
        ]
        return json.dumps(targets, sort_keys=True, separators=(",", ":"))
