# Infrahub exporter performance comparison

- Baseline: committed exporter `838e12fcfd47`, infrahub-sdk 1.17.0
- Current: working-tree exporter, infrahub-sdk 1.24.0
- Server: Infrahub testcontainers image 1.12.3
- Host: macOS-26.6.2-arm64-arm-64bit, 18 logical CPUs
- Dataset: 40 BenchmarkDevice nodes, each related to one BenchmarkSite
- Method: two runs per variant in ABBA order, 5 warmed polls per run; three cold 16-request service discovery bursts per run
- Load is GraphQL POST count and response bytes, measured at the SDK HTTP boundary. Poll time includes SDK parsing and label construction; seeding and warmup are excluded.
- All variants returned the expected node count, and output digests matched for every scenario.

| Scenario | Variant | p50 ms | p95 ms | GraphQL requests | Response KiB |
| --- | --- | ---: | ---: | ---: | ---: |
| scalar | baseline | 39.95 | 46.78 | 1 | 36.02 |
| scalar | current | 22.46 | 26.52 | 1 | 7.28 |
| related | baseline | 396.22 | 428.72 | 41 | 45.51 |
| related | current | 31.07 | 35.83 | 1 | 12.82 |
| discovery | baseline | 70.13 | 179.64 | 16 | 77.98 |
| discovery | current | 16.12 | 145.45 | 1 | 4.87 |

The service discovery row measures a cold cache under concurrent requests. The warm-cache path makes no GraphQL request in either variant.
This is a synthetic workload on one local host. The p95 values describe these samples, not production tail latency.
