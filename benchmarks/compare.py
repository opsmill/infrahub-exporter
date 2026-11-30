"""Compare the committed exporter/SDK with the working tree on one Infrahub stack."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import platform
import statistics
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import yaml
from infrahub_sdk import Config, InfrahubClient
from infrahub_testcontainers import __version__ as testcontainers_version
from infrahub_testcontainers.container import (
    PROJECT_ENV_VARIABLES,
    InfrahubDockerCompose,
)

ROOT = Path(__file__).resolve().parents[1]
BASELINE_REF = "838e12fcfd47ef34ae7641c49574587a03c8fe08"


def prepare_docker() -> None:
    if not os.environ.get("DOCKER_HOST") and not Path("/var/run/docker.sock").exists():
        context = subprocess.run(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        os.environ["DOCKER_HOST"] = context.stdout.strip()
    subprocess.run(["docker", "info"], capture_output=True, check=True, timeout=15)
    os.environ.setdefault("INFRAHUB_TESTING_TASKMGR_BACKGROUND_SVC_REPLICAS", "1")


def prepare_baseline(directory: Path, ref: str) -> Path:
    archive = subprocess.run(
        [
            "git",
            "archive",
            ref,
            "infrahub_exporter",
            "pyproject.toml",
            "uv.lock",
            "README.md",
        ],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(directory)
    print(
        "Installing committed exporter and SDK in an isolated environment",
        file=sys.stderr,
        flush=True,
    )
    subprocess.run(
        ["uv", "sync", "--project", str(directory), "--frozen", "--no-dev"], check=True
    )
    return directory / ".venv" / "bin" / "python"


async def seed(address: str, token: str, nodes: int) -> None:
    client = InfrahubClient(address=address, config=Config(api_token=token))
    await client.get_version()
    schema = yaml.safe_load(
        (ROOT / "benchmarks" / "schema.yml").read_text(encoding="utf-8")
    )
    await client.schema.load(schemas=[schema], wait_until_converged=True)

    site = await client.create(kind="BenchmarkSite", name="bench-site")
    await site.save()
    for index in range(nodes):
        device = await client.create(
            kind="BenchmarkDevice",
            name=f"bench-device-{index:03d}",
            address=f"192.0.2.{index + 1}",
            description="benchmark description " * 8,
            model="benchmark-model",
            role="benchmark-role",
            status="active",
            note="benchmark note " * 16,
            site=site.id,
        )
        await device.save()


def run_worker(
    python: Path,
    source: Path,
    variant: str,
    address: str,
    token: str,
    query_file: Path,
    rounds: int,
    burst: int,
    metrics_only: bool = False,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(source)
    env["BENCH_INFRAHUB_TOKEN"] = token
    command = [
        str(python),
        str(ROOT / "benchmarks" / "worker.py"),
        "--variant",
        variant,
        "--address",
        address,
        "--query-file",
        str(query_file),
        "--rounds",
        str(rounds),
        "--burst",
        str(burst),
    ]
    if metrics_only:
        command.append("--metrics-only")
    print(f"Measuring {variant}", file=sys.stderr, flush=True)
    process = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=600
    )
    if process.returncode:
        raise RuntimeError(
            f"{variant} worker failed (exit {process.returncode}):\n{process.stderr}"
        )
    return json.loads(process.stdout.strip().splitlines()[-1])


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * pct
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def summarize(
    runs: list[dict[str, Any]], variant: str, scenario: str
) -> dict[str, float]:
    samples = [
        sample
        for run in runs
        if run["variant"] == variant
        for sample in run[scenario]["samples"]
    ]
    return {
        "p50_ms": round(
            statistics.median(sample["elapsed_ms"] for sample in samples), 2
        ),
        "p95_ms": round(
            percentile([sample["elapsed_ms"] for sample in samples], 0.95), 2
        ),
        "calls": round(statistics.mean(sample["calls"] for sample in samples), 2),
        "response_kib": round(
            statistics.mean(sample["response_bytes"] for sample in samples) / 1024, 2
        ),
    }


def report(
    runs: list[dict[str, Any]], nodes: int, rounds: int, burst: int, baseline_ref: str
) -> str:
    for scenario, digest_key in (
        ("scalar", "labels_digest"),
        ("related", "labels_digest"),
        ("discovery", "targets_digest"),
    ):
        digests = {run[scenario][digest_key] for run in runs}
        if len(digests) != 1:
            raise AssertionError(
                f"{scenario} output differs between variants: {digests}"
            )
        count_key = "targets" if scenario == "discovery" else "nodes"
        if any(run[scenario][count_key] != nodes for run in runs):
            raise AssertionError(
                f"{scenario} did not return all {nodes} benchmark nodes"
            )

    baseline_version = next(
        run["sdk_version"] for run in runs if run["variant"] == "baseline"
    )
    current_version = next(
        run["sdk_version"] for run in runs if run["variant"] == "current"
    )
    lines = [
        "# Infrahub exporter performance comparison",
        "",
        f"- Baseline: committed exporter `{baseline_ref[:12]}`, infrahub-sdk {baseline_version}",
        f"- Current: working-tree exporter, infrahub-sdk {current_version}",
        f"- Server: Infrahub testcontainers image {os.getenv('INFRAHUB_TESTING_IMAGE_VER') or testcontainers_version}",
        f"- Host: {platform.platform()}, {os.cpu_count()} logical CPUs",
        f"- Dataset: {nodes} BenchmarkDevice nodes, each related to one BenchmarkSite",
        f"- Method: two runs per variant in ABBA order, {rounds} warmed polls per run; "
        f"three cold {burst}-request service discovery bursts per run",
        "- Load is GraphQL POST count and response bytes, measured at the SDK HTTP boundary. "
        "Poll time includes SDK parsing and label construction; seeding and warmup are excluded.",
        "- All variants returned the expected node count, and output digests matched for every scenario.",
        "",
        "| Scenario | Variant | p50 ms | p95 ms | GraphQL requests | Response KiB |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for scenario in ("scalar", "related", "discovery"):
        for variant in ("baseline", "current"):
            stats = summarize(runs, variant, scenario)
            lines.append(
                f"| {scenario} | {variant} | {stats['p50_ms']} | {stats['p95_ms']} | "
                f"{stats['calls']} | {stats['response_kib']} |"
            )
    lines.extend(
        [
            "",
            "The service discovery row measures a cold cache under concurrent requests. "
            "The warm-cache path makes no GraphQL request in either variant.",
            "This is a synthetic workload on one local host. The p95 values describe these samples, "
            "not production tail latency.",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nodes", type=int, default=12)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--burst", type=int, default=8)
    parser.add_argument("--baseline-ref", default=BASELINE_REF)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "benchmarks" / "results" / "latest"
    )
    args = parser.parse_args()
    prepare_docker()

    with tempfile.TemporaryDirectory(
        prefix="infrahub-exporter-benchmark-"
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
        print("Starting one Infrahub testcontainers stack", file=sys.stderr, flush=True)
        try:
            compose.start()
            address = f"http://localhost:{compose.get_services_port()['server']}"
            token = PROJECT_ENV_VARIABLES["INFRAHUB_TESTING_INITIAL_ADMIN_TOKEN"]
            print(f"Seeding {args.nodes} devices", file=sys.stderr, flush=True)
            asyncio.run(seed(address=address, token=token, nodes=args.nodes))
            query_file = directory / "discovery.gql"
            query_file.write_text(
                "query BenchmarkDiscovery { BenchmarkDevice { edges { node { id name { value } "
                "address { value } } } } }",
                encoding="utf-8",
            )
            runs = [
                run_worker(
                    python=baseline_python
                    if variant == "baseline"
                    else Path(sys.executable),
                    source=baseline if variant == "baseline" else ROOT,
                    variant=variant,
                    address=address,
                    token=token,
                    query_file=query_file,
                    rounds=args.rounds,
                    burst=args.burst,
                )
                for variant in ("baseline", "current", "current", "baseline")
            ]
        finally:
            compose.stop()

    markdown = report(
        runs=runs,
        nodes=args.nodes,
        rounds=args.rounds,
        burst=args.burst,
        baseline_ref=args.baseline_ref,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.with_suffix(".md").write_text(markdown, encoding="utf-8")
    args.output.with_suffix(".json").write_text(
        json.dumps(runs, indent=2) + "\n", encoding="utf-8"
    )
    print(markdown)


if __name__ == "__main__":
    main()
