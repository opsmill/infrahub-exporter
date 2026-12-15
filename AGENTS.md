# Agent guide for Infrahub Exporter

This file gives coding agents the commands, structure and rules of this repository. `CLAUDE.md`
imports it, so Claude Code and other agents read the same content.

## Project overview

A monitoring team uses Infrahub Exporter to make the data in Infrahub available to its
monitoring system. The exporter is a Python service that reads from Infrahub and provides:

- Prometheus metrics at the `/metrics` endpoint.
- Prometheus HTTP service discovery at one `/sd/{query_name}` endpoint per discovery query.
- OpenTelemetry (OTLP) metrics, sent over gRPC to a collector.

The exporter only reads from Infrahub. It never changes data.

## Rules that apply to every change

`dev/constitution.md` holds the principles of the project. Read it before planning a change.
In short:

1. The exporter only reads from Infrahub: no mutation, and no change to a node or a branch.
2. A scrape gets an answer when Infrahub does not respond. A failure is never returned as an
   empty list of target groups.
3. Metric names, labels, endpoint paths and the service discovery format are a contract with
   the operator's monitoring configuration. A change to them is a breaking change.
4. The configuration is validated by Pydantic models when the exporter starts.
5. Every function has type annotations. Exceptions are specific.
6. Each change in behavior comes with a unit test. Tests that need Infrahub carry the
   `integration` marker.
7. The API token never appears in the repository, a log, a response or a metric.
8. Make the smallest change that works, in the existing four modules.

## Development commands

The project uses [uv](https://docs.astral.sh/uv/) for dependencies and environments. Use uv in
every command, script and instruction, including the documentation. Do not use pip or Poetry.

```bash
# Install the dependencies for development
uv sync --group dev

# Run the exporter
uv run infrahub-exporter --config examples/config.yml

# Format the code
uv run ruff format .

# Check the code, the formatting and the types, as the continuous integration workflow does
uv run ruff check .
uv run ruff format --check --diff
uv run mypy .

# Run the unit tests (no network, no Docker)
uv run pytest -q

# Run the integration tests (Docker required)
uv run --group integration pytest tests/integration -m integration

# Check the YAML and Markdown files
uv run yamllint -s .
markdownlint "**/*.{md,mdx}" --ignore "**/node_modules/**"

# Build the documentation site (run `npm install` in docs/ first)
cd docs && npm run build
```

Run the Ruff checks, mypy and the unit tests before each commit.

`tasks.py` defines Invoke tasks (`format`, `lint`, `lint-ruff`, `lint-mypy`, `lint-yaml`,
`lint-markdown`, `docs`). Invoke, mypy and yamllint are in the `dev` dependency group, so
`uv run invoke ...` works after `uv sync`. markdownlint is a Node.js tool
(`npm install -g markdownlint-cli`).

## Architecture

The code is asynchronous and has four modules in `infrahub_exporter/`:

- `main.py`: the entry point and `ExporterApp`. `ExporterApp` is built from the settings and an
  Infrahub client, owns its Prometheus registry, registers the routes, and runs metric polling
  and the HTTP listener until SIGINT or SIGTERM. Tests drive it through `ExporterApp.http`.
- `config.py`: the Pydantic models for the YAML configuration. The root model is
  `SidecarSettings`.
- `metrics_exporter.py`: `MetricsExporter` polls each configured kind into label rows and
  keeps the last good rows of each kind. Its interface is `poll_once()` and
  `label_rows(kind)`. `InfoMetric` defines the name and labels of each info metric, and two
  adapters read the rows: a Prometheus collector and an OTLP callback.
- `service_discovery.py`: `ServiceDiscoveryManager` runs the GraphQL query of each discovery
  query and converts the result to Prometheus target groups. It refreshes a discovery query at
  most once per refresh interval and keeps the last good target groups for when a refresh
  fails.

## Configuration

The configuration is a YAML file. `examples/config.yml` is the reference example. Sections:

- `infrahub`: server address, API token and branch.
- `exporters`: the Prometheus and OTLP exporters, each with an `enabled` key.
- `service_discovery`: the discovery queries, each a GraphQL query file with its target field,
  label mappings and refresh interval.
- `metrics`: the node kinds to collect, each with optional filters and included fields.

An `INFRAHUB_SIDECAR_*` environment variable sets a top-level setting, such as
`INFRAHUB_SIDECAR_LISTEN_PORT`, when the YAML file does not set it. A value in the YAML file
takes precedence.

## Python version and typing

- The package supports Python 3.10 to 3.13 (`requires-python` in `pyproject.toml`). The
  continuous integration workflow runs on Python 3.12.
- The mypy settings are strict: `disallow_untyped_defs = true`. Every function needs type
  annotations.
- Use `str | None`, not `Optional[str]`.
- Log with the `infrahub-sidecar` logger of the standard `logging` module. Do not use `print`.

## Documentation

- Update `docs/docs/` in the same change when an operator can observe the change: a
  configuration key, an endpoint, a metric, a label or a command-line option.
- `docs/` is public. The `sync-docs.yml` workflow copies it to `opsmill/infrahub-docs`.
- Vale checks `docs/` with the styles in `.vale/styles`.
- Developer documentation goes under `dev/`, which is not published. See `dev/README.md`.

## Specification workflow

New features follow the Spec Kit workflow with the OpsMill extension. `dev/README.md` lists the
commands and the installed versions.

- Specifications live in `dev/specs/`, one directory per specification. `specs` is a symbolic
  link to it.
- `/speckit-specify`, `/speckit-plan`, `/speckit-tasks` and `/speckit-implement` are the main
  steps. `/speckit-opsmill-prep`, `/speckit-opsmill-implement` and `/speckit-opsmill-auto` each
  run several steps with a single command.
- `/speckit-opsmill-extract` copies the lasting content of a finished specification into
  `dev/adr/`, `dev/knowledge/` and `dev/guidelines/`, then moves the specification directory to
  `dev/specs/archive/`.
- `/speckit-specify` creates a feature branch first, named after a JPD (`infp-<n>`) or Jira
  epic (`ifc-<n>`) reference that you give it. Start a specification from a clean working
  tree.
- Automatic commits by the Spec Kit `git` extension are turned off in
  `.specify/extensions/git/git-config.yml`. The `/speckit-opsmill-*` commands commit each phase
  with `/speckit-checkpoint-commit`.
- Do not edit files under `.specify/` or `.agents/skills/speckit-*` by hand. Upgrade them with
  the `specify` command-line tool.

## Releases

Publishing a GitHub release runs `.github/workflows/release.yml`. It checks that the release
tag is `v` followed by the version in `pyproject.toml`, uploads the package to PyPI with Trusted
Publishing, and attaches the wheel and the source distribution to the release. Change the
version in `pyproject.toml` in a pull request before you publish the release.

## Git and pull requests

- Do not force-push a shared branch.
- Keep a commit small and about one subject. Write the subject in the imperative.
- An agent identifies itself in the commit message with a `Co-Authored-By` line.
- The pull request body states the problem, the solution, and each change that an operator can
  observe.

## Agent files

`AGENTS.md` is the single source for agent instructions. `CLAUDE.md` imports it with
`@AGENTS.md` and adds only the block between the `SPECKIT` markers. Spec Kit replaces that
block with a pointer to the current `plan.md` after `/speckit-specify` and `/speckit-plan`, so
do not write other instructions inside it. `.claude/skills`,
`.claude/commands` and `.claude/rules` are symbolic links to the directories in `.agents/`.
