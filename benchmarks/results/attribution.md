# Metric polling performance attribution

- Server: Infrahub image 1.12.4
- Host: macOS-26.6.2-arm64-arm-64bit, 18 logical CPUs
- Dataset: 40 BenchmarkDevice nodes, each related to one BenchmarkSite
- Method: two runs per variant in a mirrored order, 5 warmed polls per run
- Baseline: committed exporter `838e12fcfd47` and SDK 1.17.0
- SDK only: committed exporter and SDK 1.24.0
- Current: working-tree exporter and SDK 1.24.0
- All variants returned identical labels and node counts.
- New exporter with SDK 1.17.0 is incompatible: that SDK does not accept `only=`.
- Service discovery is excluded because the committed exporter calls an SDK argument removed in 1.24.0.
- The SDK-only pair also uses different transitive dependencies from the two frozen environments; its timing difference is not attributable to the SDK package alone.

| Workload | Variant | p50 ms | p95 ms | GraphQL requests | Response KiB |
| --- | --- | ---: | ---: | ---: | ---: |
| scalar | baseline | 45.75 | 61.29 | 1 | 36.02 |
| scalar | sdk_only | 40.93 | 45.77 | 1 | 36.02 |
| scalar | current | 24.05 | 33.19 | 1 | 7.28 |
| related | baseline | 630.4 | 1259.19 | 41 | 45.51 |
| related | sdk_only | 444.2 | 584.61 | 41 | 45.51 |
| related | current | 30.3 | 38.02 | 1 | 12.82 |

Timings include network calls, SDK parsing, and label construction; seeding and warmup are excluded.
