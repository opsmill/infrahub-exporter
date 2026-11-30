# Infrahub Exporter constitution

A monitoring team uses Infrahub Exporter to make the data in Infrahub available to its
monitoring system. Prometheus scrapes node metrics from the exporter and reads its list of
scrape targets from it. An OpenTelemetry collector receives the same metrics over OTLP.

Alert rules, dashboards and scrape configurations depend on what the exporter returns. The
principles below therefore put two things first: the exporter never changes data in Infrahub,
and a monitoring system keeps a usable answer when Infrahub does not respond.

## Core principles

### I. The exporter only reads from Infrahub

- The exporter MUST only read from Infrahub: GraphQL queries and the read methods of the
  Infrahub SDK. It MUST NOT run a GraphQL mutation or create, update or delete a node.
- An operator MUST be able to run the exporter with an API token that has read permission only.
- The exporter MUST read from the branch named in the configuration. It MUST NOT create,
  merge, rebase or delete a branch.
- A feature that writes to Infrahub is outside the scope of this project. It needs an amendment
  to this constitution before any specification is written.

**Rationale:** An operator deploys the exporter next to a production Infrahub and leaves it
running. Because the exporter cannot write, a wrong configuration or a defect can produce wrong
monitoring data, but it cannot change the source of truth.

### II. A scrape gets an answer when Infrahub does not respond

- A request to the metrics endpoint MUST return the values that the polling loop stored. The
  request MUST NOT send a query to Infrahub.
- A failed poll for one node kind MUST NOT stop the polling loop or the poll of another kind.
- A service discovery endpoint MUST send at most one query to Infrahub per refresh interval of
  its discovery query. Requests that arrive during a refresh MUST share that refresh.
- When the refresh of a discovery query fails and last good target groups exist, the endpoint
  MUST return the last good target groups and the exporter MUST log the failure.
- When the refresh fails and no last good target groups exist, the endpoint MUST return an HTTP
  error status. It MUST NOT return an empty list of target groups, because Prometheus removes
  every target of a scrape job when it receives an empty list.
- A failure MUST NOT be stored as a result. The next request sends the query to Infrahub again.

**Rationale:** A monitoring system has to keep working during an Infrahub outage or upgrade. An
empty answer that looks valid removes targets and silences alerts at the moment an operator
needs them.

### III. Metric names, labels and target groups are a contract

- The following are a contract with the operator's monitoring configuration:
    - The name of each metric, in the form `infrahub_<kind>_info`.
    - The labels of each metric: `id`, `hfid`, and the attributes and relationships that the
      configuration includes.
    - The path of each endpoint: `/` for health, the metrics path, and `/sd/<query name>`.
    - The JSON format of a service discovery response, which is the Prometheus HTTP service
      discovery format.
- A change that renames or removes a metric, a label or an endpoint, or that changes the value
  of a label for the same data, is a breaking change. It MUST be stated in the pull request and
  in the release notes, and the documentation MUST describe how to adapt.
- A new metric or label MUST be optional. An operator who does not change the configuration
  MUST keep the same output after an upgrade.

**Rationale:** Alert rules and dashboards select metrics by name and by label. A renamed label
does not produce an error in Prometheus; the alert rule stops matching and nobody is told.

### IV. The configuration is validated when the exporter starts

- Every configuration key MUST be a field of a Pydantic model in `infrahub_exporter/config.py`,
  with a type and, when the key is optional, a default value.
- The exporter MUST refuse to start with a configuration that is missing, empty or invalid, and
  the error message MUST name the problem.
- A value in the YAML file takes precedence over an `INFRAHUB_SIDECAR_*` environment variable.
  A change to that order is a breaking change under Principle III.
- A new configuration key MUST be added to `examples/config.yml` and to the configuration guide
  in `docs/docs/guides/` in the same pull request.

**Rationale:** The exporter runs unattended. A configuration error that stops the start is
visible to the operator at deployment; one that appears hours later as missing metrics is not.

### V. Typed code and specific errors

- Every function MUST have type annotations for its parameters and its return value. The
  project's mypy settings set `disallow_untyped_defs`.
- Code MUST use the current annotation syntax: `str | None`, not `Optional[str]`.
- Code MUST raise and catch specific exception types. A broad `except Exception` is allowed
  only where it keeps the exporter running: around one iteration of the polling loop, around
  the refresh of one discovery query, and at startup. Such a handler MUST log the error, and
  MUST NOT turn the failure into a result that looks valid.
- The exporter MUST log through the standard `logging` module with the `infrahub-sidecar`
  logger. It MUST NOT use `print`.

**Rationale:** The exporter converts between three data formats: Infrahub nodes, Prometheus
metrics and OTLP metrics. Type annotations show a wrong field or a missing value before the
exporter is deployed.

### VI. Each change comes with tests

- A change in behavior MUST come with a unit test in `tests/` in the same pull request.
- The unit tests MUST run without a network connection and without Docker.
- A test that needs a running Infrahub MUST carry the `integration` marker and live in
  `tests/integration/`. The default test run leaves these tests out.
- A fix for a defect MUST come with a test that fails without the fix.
- Tests for failure cases are required, not optional: an Infrahub that does not respond, a
  schema kind that does not exist, an attribute or relationship that a node does not have, and
  an empty result.

**Rationale:** Most defects in an exporter appear when Infrahub fails, or returns data that the
code does not handle. Those cases do not occur in a manual test against a healthy Infrahub.

### VII. Secrets stay out of the repository and the logs

- The Infrahub API token MUST come from the configuration of the deployment. It MUST NOT be
  committed to the repository.
- The exporter MUST NOT write the API token to a log message, an error message, an HTTP
  response, a metric or a label.
- Example configurations MUST use placeholder values. They MUST NOT contain a real token, a
  real hostname of an OpsMill or customer system, or customer data.
- An error message returned over HTTP MUST NOT contain the content of a GraphQL response or a
  stack trace.

**Rationale:** The endpoints of the exporter are read by other systems and are often reachable
by a whole monitoring network. Anything the exporter returns or logs has to be safe to view.

### VIII. The smallest change that works

- The exporter is four modules. A change MUST follow their structure before it adds a module.
- A new abstraction MUST have at least two callers that exist today.
- A new dependency MUST be justified in the pull request.
- A pull request MUST NOT mix a refactoring with a change in behavior.

**Rationale:** An operator can read a small exporter in full before deploying it, and a
maintainer can review a small change completely.

## Quality gates

These commands MUST pass before a pull request is merged. They are the commands that the
continuous integration workflow runs.

```bash
uv sync --frozen --group dev
uv run ruff check .
uv run ruff format --check --diff
uv run pytest -q
yamllint -s .
```

The integration tests need Docker. Run them when a change affects the queries sent to Infrahub
or the format of an endpoint:

```bash
uv sync --frozen --group integration
uv run --group integration pytest tests/integration -m integration
```

Documentation under `docs/` MUST pass Vale with the styles in `.vale/styles`, and the
documentation site MUST build.

The continuous integration workflow does not run mypy, and mypy is not in a dependency group.
Until it is, a reviewer checks the type annotations that Principle V requires.

## Documentation

- A change that an operator can observe MUST update `docs/docs/` in the same pull request.
  This covers a configuration key, an endpoint, a metric, a label and a command-line option.
- The `sync-docs.yml` workflow copies `docs/` to the `opsmill/infrahub-docs` repository, which
  publishes it. Content under `docs/` is therefore public documentation.
- Material for developers lives under `dev/`: specifications in `dev/specs/`, decision records
  in `dev/adr/`, and knowledge, guidelines and guides in the directories with those names.

## Governance

This constitution is the reference for development standards in the `infrahub-exporter`
project. Where it conflicts with another document in the repository, the constitution applies.

- **Compliance:** Every pull request and review MUST check the change against these principles.
  A reviewer SHOULD name the principle when reporting a problem, for example "Principle II: the
  endpoint returns an empty list when the query fails".
- **Amendments:** An amendment needs a written proposal with its reason, the approval of a
  maintainer, a plan for existing code and configurations that the amendment affects, and a new
  version number.
- **Versioning:** The constitution has its own semantic version, separate from the version of
  the `infrahub-exporter` package.
    - **MAJOR:** a principle is removed or redefined.
    - **MINOR:** a principle is added, or guidance is extended in a way that changes what is
      required.
    - **PATCH:** wording is clarified without a change in what is required.
- **Day-to-day guidance:** `AGENTS.md` holds the commands and conventions for daily work, and
  `dev/` holds the developer documentation. These documents implement the principles above.
- **Terms:** `GLOSSARY.md` at the root of the repository defines the terms used here, such as
  discovery query and target group.

**Version**: 1.0.0 | **Ratified**: TODO(RATIFICATION_DATE): a maintainer has not ratified this version yet | **Last Amended**: 2026-11-30
