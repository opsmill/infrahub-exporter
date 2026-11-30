"""Measure one exporter/SDK pair against an already seeded Infrahub server."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import infrahub_sdk
from infrahub_sdk import Config, InfrahubClient

from infrahub_exporter.config import (
    InfrahubConfig,
    MetricsConfig,
    MetricsKind,
    ServiceDiscoveryQuery,
    SidecarSettings,
)
from infrahub_exporter.metrics_exporter import MetricsExporter
from infrahub_exporter.service_discovery import ServiceDiscoveryManager


class RequestCounter:
    def __init__(self, client: InfrahubClient) -> None:
        self.calls = 0
        self.response_bytes = 0
        self.network_ms = 0.0
        original_post = client._post

        async def count_post(*args: Any, **kwargs: Any) -> Any:
            start = time.perf_counter()
            response = await original_post(*args, **kwargs)
            self.calls += 1
            self.response_bytes += len(response.content)
            self.network_ms += (time.perf_counter() - start) * 1000
            return response

        setattr(client, "_post", count_post)

    def reset(self) -> None:
        self.calls = 0
        self.response_bytes = 0
        self.network_ms = 0.0

    def snapshot(self) -> dict[str, float | int]:
        return {
            "calls": self.calls,
            "response_bytes": self.response_bytes,
            "network_ms": round(self.network_ms, 3),
        }


def digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


async def poll(exporter: Any, kind: MetricsKind) -> None:
    # compare.py also runs this worker against an exporter extracted from an
    # older git ref, which has only the private `_fetch_and_store`.
    if hasattr(exporter, "poll_once"):
        await exporter.poll_once()
    else:
        await exporter._fetch_and_store(kind)


def label_rows(exporter: Any, kind: MetricsKind) -> list[dict[str, Any]]:
    if hasattr(exporter, "label_rows"):
        return list(exporter.label_rows(kind.kind) or [])
    return [entry.labels for entry in exporter._store.get(kind.kind, [])]


async def measure_metrics(
    client: InfrahubClient, counter: RequestCounter, rounds: int, include: list[str]
) -> dict[str, Any]:
    kind = MetricsKind(kind="BenchmarkDevice", include=include)
    exporter = MetricsExporter(
        client=client,
        settings=SidecarSettings(
            infrahub=InfrahubConfig(token="benchmark", branch="main"),
            metrics=MetricsConfig(kind=[kind]),
        ),
    )
    await poll(exporter, kind)

    samples: list[dict[str, Any]] = []
    for _ in range(rounds):
        counter.reset()
        start = time.perf_counter()
        await poll(exporter, kind)
        elapsed_ms = (time.perf_counter() - start) * 1000
        samples.append({"elapsed_ms": round(elapsed_ms, 3), **counter.snapshot()})

    labels = sorted(label_rows(exporter, kind), key=lambda entry: entry["id"])
    return {"samples": samples, "nodes": len(labels), "labels_digest": digest(labels)}


async def measure_discovery(
    client: InfrahubClient, counter: RequestCounter, query_file: Path, burst: int
) -> dict[str, Any]:
    query = ServiceDiscoveryQuery(
        file_path=str(query_file),
        target_field="address.value",
        label_mappings={"device": "name.value"},
        refresh_interval_seconds=60,
    )
    samples: list[dict[str, Any]] = []
    targets: list[dict[str, Any]] = []
    for _ in range(3):
        manager = ServiceDiscoveryManager(client)
        gate = asyncio.Event()

        async def request() -> list[dict[str, Any]]:
            await gate.wait()
            return await manager.get_targets(query)

        tasks = [asyncio.create_task(request()) for _ in range(burst)]
        await asyncio.sleep(0)
        counter.reset()
        start = time.perf_counter()
        gate.set()
        responses = await asyncio.gather(*tasks)
        elapsed_ms = (time.perf_counter() - start) * 1000
        assert all(response == responses[0] for response in responses)
        targets = responses[0]
        samples.append({"elapsed_ms": round(elapsed_ms, 3), **counter.snapshot()})

    return {
        "samples": samples,
        "targets": len(targets),
        "targets_digest": digest(targets),
    }


async def run(args: argparse.Namespace) -> dict[str, Any]:
    client = InfrahubClient(
        address=args.address,
        config=Config(
            api_token=os.environ["BENCH_INFRAHUB_TOKEN"], default_branch="main"
        ),
    )
    counter = RequestCounter(client)
    scalar = await measure_metrics(
        client=client, counter=counter, rounds=args.rounds, include=["name"]
    )
    related = await measure_metrics(
        client=client, counter=counter, rounds=args.rounds, include=["name", "site"]
    )
    result = {
        "variant": args.variant,
        "sdk_version": infrahub_sdk.__version__,
        "scalar": scalar,
        "related": related,
    }
    if not args.metrics_only:
        result["discovery"] = await measure_discovery(
            client=client,
            counter=counter,
            query_file=Path(args.query_file),
            burst=args.burst,
        )
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--variant", required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--query-file", required=True)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--burst", type=int, default=8)
    parser.add_argument("--metrics-only", action="store_true")
    args = parser.parse_args()
    result = asyncio.run(run(args))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
