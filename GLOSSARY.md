# Infrahub Exporter

The exporter reads nodes from Infrahub and presents them to monitoring systems as metrics and as Prometheus service discovery targets.

## Metrics

**Kind**:
The Infrahub schema name of a node type, such as `InfraDevice`.
_Avoid_: node type, model

**Info metric**:
A gauge with the value 1 for each node of a **kind**, whose labels describe that node.

## Service discovery

**Discovery query**:
One configured GraphQL query file whose result produces the **target groups** for one `/sd/<name>` endpoint. Its name is the configured `name`, or the file name up to its first dot.
_Avoid_: SD query

**Field path**:
A dot-separated path, such as `site.name.value` or `tags[]`, that selects a value in each node of a **discovery query** response. `target_field`, `port_field` and `label_mappings` are field paths.

**Target group**:
The Prometheus term for a list of scrape targets that share one set of labels.

**Last good target groups**:
The **target groups** from the most recent successful refresh of a **discovery query**.
