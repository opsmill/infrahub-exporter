<!-- markdownlint-disable -->
![Infrahub Logo](https://assets-global.website-files.com/657aff4a26dd8afbab24944b/657b0e0678f7fd35ce130776_Logo%20INFRAHUB.svg)
<!-- markdownlint-restore -->

# Infrahub Exporter

[Infrahub](https://github.com/opsmill/infrahub) by [OpsMill](https://opsmill.com) acts as a central hub to manage the data, templates and playbooks that powers your infrastructure. At its heart, Infrahub is built on 3 fundamental pillars:

- **A Flexible Schema**: A model of the infrastructure and the relation between the objects in the model, that's easily extensible.
- **Version Control**: Natively integrated into the graph database which opens up some new capabilities like branching, diffing, and merging data directly in the database.
- **Unified Storage**: By combining a graph database and git, Infrahub stores data and code needed to manage the infrastructure.

## Introduction

Infrahub Exporter is a service that exports metrics and service discovery information from Infrahub to monitoring systems like Prometheus and OpenTelemetry.

Infrahub Exporter acts as a bridge between your Infrahub instance and monitoring tools, providing:

1. **Metrics Export**: Collects and exposes metrics from Infrahub nodes for monitoring
2. **Service Discovery**: Provides dynamic service discovery for Prometheus based on Infrahub data
3. **OpenTelemetry Integration**: Supports sending metrics to OpenTelemetry collectors

## Using Infrahub exporter

Documentation for using Infrahub exporter is available in the [Infrahub Exporter documentation](https://docs.infrahub.app/integrations/exporter/).

## Testing

Run the fast tests with:

```bash
uv run pytest
```

The integration suite starts a real Infrahub stack with `infrahub-testcontainers` and needs a running Docker engine:

```bash
uv run --group integration pytest tests/integration -m integration
```

The stack uses the Infrahub image matching the installed `infrahub-testcontainers` version. Set `INFRAHUB_TESTING_IMAGE_VER` to test another image tag.

## Benchmarking

With Docker running, compare the committed pre-optimization exporter against the current working tree on the same Infrahub stack:

```bash
uv run --group integration python benchmarks/compare.py
uv run --group integration python benchmarks/attribution.py
```

The runners use the baseline commit pinned in `benchmarks/compare.py`. The attribution runner also measures the old exporter with the new SDK to separate SDK changes from exporter changes in metric polling. Both write sample data and Markdown reports under `benchmarks/results/`. See the [benchmark summary](benchmarks/results/summary.md) for the measured workloads and results.

An [artifact-based service discovery prototype](examples/artifact-sd/README.md) shows how Infrahub can generate the target list for Prometheus directly. Its integration test uses a real Infrahub stack and Prometheus container.
