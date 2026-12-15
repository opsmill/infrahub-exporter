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
One configured GraphQL query file whose result produces the **target groups** for one `/sd/<name>` endpoint.
_Avoid_: SD query

**Target group**:
The Prometheus term for a list of scrape targets that share one set of labels.

**Last good target groups**:
The **target groups** from the most recent successful refresh of a **discovery query**.
