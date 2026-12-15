# Exporter benchmark summary

## Current Infrahub image: 1.12.4

Infrahub [1.12.4](https://github.com/opsmill/infrahub/releases/tag/infrahub-v1.12.4) is the latest release as of 2026-11-28. The 40-device benchmark was rerun against that image with identical data and output digests for the old and current exporter.

| Workload | Old p50 | Current p50 | Speedup | GraphQL requests, old → current | Response data, old → current |
| --- | ---: | ---: | ---: | ---: | ---: |
| Scalar labels | 42.53 ms | 24.23 ms | 1.76× | 1 → 1 | 36.02 → 7.28 KiB |
| Relationship labels | 455.62 ms | 28.78 ms | 15.83× | 41 → 1 | 45.51 → 12.82 KiB |
| Concurrent discovery, 16 callers | 93.95 ms | 19.30 ms | 4.87× | 16 → 1 | 77.98 → 4.87 KiB |

The [attribution run](attribution.md) held the exporter code fixed while upgrading the SDK, then held SDK 1.24.0 fixed while changing the exporter. It measured metric polling on a separate 1.12.4 stack:

| Workload | Old exporter + SDK 1.17 | Old exporter + SDK 1.24 | New exporter + SDK 1.24 |
| --- | ---: | ---: | ---: |
| Scalar labels, p50 | 45.75 ms | 40.93 ms | 24.05 ms |
| Relationship labels, p50 | 630.40 ms | 444.20 ms | 30.30 ms |
| Relationship GraphQL requests | 41 | 41 | 1 |

The SDK upgrade improved poll time, but it did not reduce request count or response size in the old exporter. The larger gain comes from this exporter's narrower query and removal of per-device relationship fetches. The SDK-only comparison uses the respective frozen dependency environments, so its timing difference also includes transitive dependency changes. The new exporter cannot run on SDK 1.17.0 because `only=` is unsupported there. Discovery is excluded from attribution because the old discovery code calls an argument removed in SDK 1.24.0; the current exporter's per-query lock accounts for the 16 → 1 request reduction under concurrent cold-cache requests.

The detailed [1.12.4 comparison](forty_latest.md), [attribution samples](attribution.md), and raw JSON files are stored alongside this summary. These measurements use a synthetic dataset on one macOS host. Request counts and response bytes are measured at the SDK HTTP boundary. Timings include network calls, SDK parsing, and label or target construction; server startup, data seeding, and worker warmup are excluded. Production server CPU and steady-state scrape throughput were not measured.

## Earlier 1.12.3 run

Compared exporter commit `838e12fcfd47` with infrahub-sdk 1.17.0 against the current working tree with infrahub-sdk 1.24.0. Both ran against the same Infrahub 1.12.3 testcontainers image and the same data in each run. The benchmark alternated baseline, current, current, baseline, with five warmed polls per variant run. All metric labels and service discovery targets matched.

| Workload | Nodes | Baseline p50 | Current p50 | Speedup | GraphQL requests, old → new | Response data, old → new |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Scalar labels | 12 | 21.38 ms | 13.14 ms | 1.63× | 1 → 1 | 10.83 → 2.22 KiB |
| Relationship labels | 12 | 134.16 ms | 16.38 ms | 8.19× | 13 → 1 | 13.68 → 3.88 KiB |
| Concurrent discovery, 8 callers | 12 | 31.56 ms | 10.08 ms | 3.13× | 8 → 1 | 11.87 → 1.48 KiB |
| Scalar labels | 40 | 39.95 ms | 22.46 ms | 1.78× | 1 → 1 | 36.02 → 7.28 KiB |
| Relationship labels | 40 | 396.22 ms | 31.07 ms | 12.75× | 41 → 1 | 45.51 → 12.82 KiB |
| Concurrent discovery, 16 callers | 40 | 70.13 ms | 16.12 ms | 4.35× | 16 → 1 | 77.98 → 4.87 KiB |

The relationship path removes one peer fetch per device; the `only` selection reduces the scalar query's response size by about 80%. The discovery lock reduces a cold concurrent refresh to one GraphQL query. A warm discovery cache makes no GraphQL request in either version.

These measurements use a synthetic dataset on one macOS host. Request counts and response bytes are measured at the SDK HTTP boundary. The timings include network calls, SDK parsing, and label or target construction; they exclude server startup, data seeding, and each worker's warmup. They do not measure production server CPU or steady-state scrape throughput. The detailed samples and p95 values are in [12-device results](latest.md) and [40-device results](forty.md), with raw JSON alongside each report.

The 40-device discovery run had one 187.89 ms current-version burst, so its p95 is sensitive to that outlier. The request counts are stable across all measured bursts.
