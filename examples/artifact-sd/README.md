# Prometheus discovery from an Infrahub artifact

This prototype generates one Prometheus HTTP service discovery document in Infrahub. It does not change the exporter's existing `/sd/*` routes.

1. Load `schema.yml` into Infrahub. Create `ExporterTarget` nodes with `name` and `address` values; `address` includes the scrape port, for example `192.0.2.10:9100`.
2. Create one `ExporterDiscovery` named `prometheus` and add the target nodes to its `devices` relationship. Create a `CoreStandardGroup` named `exporter-prometheus-sd` containing **only** that discovery node.
3. Commit `.infrahub.yml`, `queries/`, and `transforms/` at the root of a Git repository and connect it to Infrahub. The artifact definition imports from that repository and generates one artifact for the group's single member.
   Check the saved query with `uv run --with 'infrahub-sdk[ctl]' infrahubctl graphql query-report exporter_prometheus_sd --online`; it should report `Targets unique nodes: true`. The exporter's environment installs the `infrahubctl` command without the `ctl` extra it needs to run, so `--with` adds that extra for this one command.
4. Find the artifact ID by querying `CoreArtifact` with `object__ids: ["<discovery-node-id>"]`. Use the artifact ID in Prometheus:

```yaml
scrape_configs:
  - job_name: infrahub-artifact-sd
    http_sd_configs:
      - url: https://infrahub.example/api/artifact/<artifact-id>?branch=main
        refresh_interval: 60s
        http_headers:
          X-INFRAHUB-KEY:
            files:
              - /etc/prometheus/secrets/infrahub-token
```

The saved query starts at one uniquely named `ExporterDiscovery`, so Infrahub can trace a change to a related target back to this artifact. The Transformation returns a JSON **string** containing a top-level array, as Prometheus requires. Returning a Python list would cause Infrahub to store its Python string representation instead.

Artifact regeneration after a merge is asynchronous. If generation fails, Infrahub can keep serving the previous content with HTTP 200. Monitor artifact task failures and content age separately from Prometheus's HTTP SD request success. The integration test in `tests/integration/test_artifact_sd.py` exercises creation, membership add and removal, direct artifact retrieval, and discovery by Prometheus 3.16.0.
