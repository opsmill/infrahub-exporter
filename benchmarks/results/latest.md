# Infrahub exporter performance comparison

- Baseline: committed exporter `838e12fcfd47`, infrahub-sdk 1.17.0
- Current: working-tree exporter, infrahub-sdk 1.24.0
- Server: Infrahub testcontainers image 1.12.3
- Host: macOS-26.6.2-arm64-arm-64bit, 18 logical CPUs
- Dataset: 12 BenchmarkDevice nodes, each related to one BenchmarkSite
- Method: two runs per variant in ABBA order, 5 warmed polls per run; three cold 8-request service discovery bursts per run
- Load is GraphQL POST count and response bytes, measured at the SDK HTTP boundary. Poll time includes SDK parsing and label construction; seeding and warmup are excluded.
- All variants returned the expected node count, and output digests matched for every scenario.

| Scenario | Variant | p50 ms | p95 ms | GraphQL requests | Response KiB |
| --- | --- | ---: | ---: | ---: | ---: |
| scalar | baseline | 21.38 | 26.21 | 1 | 10.83 |
| scalar | current | 13.14 | 18.08 | 1 | 2.22 |
| related | baseline | 134.16 | 169.15 | 13 | 13.68 |
| related | current | 16.38 | 20.24 | 1 | 3.88 |
| discovery | baseline | 31.56 | 185.32 | 8 | 11.87 |
| discovery | current | 10.08 | 10.81 | 1 | 1.48 |

The service discovery row measures a cold cache under concurrent requests. The warm-cache path makes no GraphQL request in either variant.
This is a synthetic workload on one local host. The p95 values describe these samples, not production tail latency.
