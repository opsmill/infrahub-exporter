"""Separate SDK and exporter effects for metric polling on one Infrahub stack."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import sys
import tempfile
from pathlib import Path
from typing import Any

from infrahub_testcontainers import __version__ as testcontainers_version
from infrahub_testcontainers.container import (
    PROJECT_ENV_VARIABLES,
    InfrahubDockerCompose,
)

from compare import (
    BASELINE_REF,
    ROOT,
    prepare_baseline,
    prepare_docker,
    run_worker,
    seed,
    summarize,
)


def report(
    runs: list[dict[str, Any]], nodes: int, rounds: int, baseline_ref: str
) -> str:
    variants = ("baseline", "sdk_only", "current")
    for scenario in ("scalar", "related"):
        digests = {run[scenario]["labels_digest"] for run in runs}
        if len(digests) != 1 or any(run[scenario]["nodes"] != nodes for run in runs):
            raise AssertionError(f"{scenario} outputs do not match across variants")

    baseline_version = next(
        run["sdk_version"] for run in runs if run["variant"] == "baseline"
    )
    current_version = next(
        run["sdk_version"] for run in runs if run["variant"] == "current"
    )
    lines = [
        "# Metric polling performance attribution",
        "",
        f"- Server: Infrahub image {os.getenv('INFRAHUB_TESTING_IMAGE_VER') or testcontainers_version}",
        f"- Host: {platform.platform()}, {os.cpu_count()} logical CPUs",
        f"- Dataset: {nodes} BenchmarkDevice nodes, each related to one BenchmarkSite",
        f"- Method: two runs per variant in a mirrored order, {rounds} warmed polls per run",
        f"- Baseline: committed exporter `{baseline_ref[:12]}` and SDK {baseline_version}",
        f"- SDK only: committed exporter and SDK {current_version}",
        f"- Current: working-tree exporter and SDK {current_version}",
        "- All variants returned identical labels and node counts.",
        f"- The new exporter is not run with SDK {baseline_version}: it requires an SDK that accepts `only=`.",
        f"- Service discovery is excluded because the committed exporter passes an argument that SDK {current_version} does not accept.",
        "- The SDK-only pair also uses different transitive dependencies from the two frozen environments; its timing difference is not attributable to the SDK package alone.",
        "",
        "| Workload | Variant | p50 ms | p95 ms | GraphQL requests | Response KiB |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for scenario in ("scalar", "related"):
        for variant in variants:
            stats = summarize(runs, variant, scenario)
            lines.append(
                f"| {scenario} | {variant} | {stats['p50_ms']} | {stats['p95_ms']} | "
                f"{stats['calls']} | {stats['response_kib']} |"
            )
    lines.extend(
        [
            "",
            "Timings include network calls, SDK parsing, and label construction; seeding and warmup are excluded.",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nodes", type=int, default=40)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--baseline-ref", default=BASELINE_REF)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "benchmarks" / "results" / "attribution"
    )
    args = parser.parse_args()
    prepare_docker()
    with tempfile.TemporaryDirectory(
        prefix="infrahub-exporter-attribution-"
    ) as temporary:
        directory = Path(temporary)
        baseline = directory / "baseline"
        baseline.mkdir()
        baseline_python = prepare_baseline(baseline, args.baseline_ref)

        stack_dir = directory / "stack"
        stack_dir.mkdir()
        for key in (
            "INFRAHUB_TESTING_LOCAL_REMOTE_GIT_DIRECTORY",
            "INFRAHUB_TESTING_LOCAL_DB_BACKUP_DIRECTORY",
        ):
            (stack_dir / PROJECT_ENV_VARIABLES[key]).mkdir()
        compose = InfrahubDockerCompose.init(
            directory=stack_dir,
            version=os.getenv("INFRAHUB_TESTING_IMAGE_VER") or testcontainers_version,
        )
        print("Starting Infrahub testcontainers stack", file=sys.stderr, flush=True)
        try:
            compose.start()
            address = f"http://localhost:{compose.get_services_port()['server']}"
            token = PROJECT_ENV_VARIABLES["INFRAHUB_TESTING_INITIAL_ADMIN_TOKEN"]
            asyncio.run(seed(address, token, args.nodes))
            variants = (
                "baseline",
                "sdk_only",
                "current",
                "current",
                "sdk_only",
                "baseline",
            )
            runs = [
                run_worker(
                    python=baseline_python
                    if variant == "baseline"
                    else Path(sys.executable),
                    source=baseline if variant in ("baseline", "sdk_only") else ROOT,
                    variant=variant,
                    address=address,
                    token=token,
                    query_file=directory / "unused.gql",
                    rounds=args.rounds,
                    burst=1,
                    metrics_only=True,
                )
                for variant in variants
            ]
        finally:
            compose.stop()

    markdown = report(runs, args.nodes, args.rounds, args.baseline_ref)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.with_suffix(".md").write_text(markdown, encoding="utf-8")
    args.output.with_suffix(".json").write_text(
        json.dumps(runs, indent=2) + "\n", encoding="utf-8"
    )
    print(markdown)


if __name__ == "__main__":
    main()
