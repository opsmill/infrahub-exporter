# Developer documentation

This directory holds the material that developers and coding agents use to change Infrahub
Exporter. Documentation for operators is under `docs/` and is published.

| Path | Content | Written by |
|---|---|---|
| `constitution.md` | The principles that every specification, plan and pull request is checked against. | A maintainer, by amendment |
| `specs/` | One directory per specification: `spec.md`, `plan.md`, `tasks.md` and the files Spec Kit adds. | The `/speckit-*` commands |
| `adr/` | Architecture decision records, one file per decision. | `/speckit-opsmill-extract`, or a developer from `adr/template.md` |
| `knowledge/` | How a part of the exporter works and why. | `/speckit-opsmill-extract` |
| `guidelines/` | Rules for writing code and tests in this repository. | `/speckit-opsmill-extract` |
| `guides/` | Step-by-step procedures for a development task. | A developer |

`specs` at the root of the repository is a symbolic link to `dev/specs`.
`.specify/memory/constitution.md` is a symbolic link to `dev/constitution.md`.

## Specification workflow

The repository uses [Spec Kit](https://github.com/github/spec-kit) with the OpsMill extension.
In Claude Code, each step is a command:

1. `/speckit-specify` writes `spec.md` for a feature on a new feature branch.
2. `/speckit-clarify` asks about the points that the specification leaves open.
3. `/speckit-plan` writes `plan.md` and the design files, then runs the critique.
4. `/speckit-tasks` writes `tasks.md`.
5. `/speckit-implement` carries out the tasks.
6. `/speckit-opsmill-extract` copies the lasting content of a finished specification into
   `adr/`, `knowledge/` and `guidelines/`, adds the new files to this README, and moves the
   specification directory to `specs/archive/`.

The OpsMill extension adds commands that each run several steps with a single command:

- `/speckit-opsmill-prep` runs steps 1, 3 and 4 with the critique, and stops before
  implementation.
- `/speckit-opsmill-implement` carries out an existing `tasks.md` and reviews the result.
- `/speckit-opsmill-auto` runs preparation and implementation, and stops before extraction.
- `/speckit-opsmill-qa` writes a checklist for a manual test of the feature.
- `/speckit-opsmill-summary` and `/speckit-opsmill-retrospect` record what a session did and
  what to improve in the agent instructions.

## Installed Spec Kit components

| Component | Version | Kind |
|---|---|---|
| Spec Kit | 1.2.5 | Core, with the Claude integration |
| `git` | 1.0.0 | Extension |
| `checkpoint` | 1.0.0 | Extension |
| `critique` | 1.0.0 | Extension |
| `agent-context` | 1.0.2 | Extension |
| `opsmill` | 1.4.1 | Extension |
| `critique-opsmill` | 1.0.0 | Preset |
| `taskstoissues-jira` | 1.0.0 | Preset |

The files were copied from the `opsmill/infrahub-sync` repository, which has the same versions.
Upgrade them with the `specify` command-line tool, not by editing files under `.specify/` or
`.agents/skills/`.

The `taskstoissues-jira` preset reads its Jira project from `dev/jira.yml`. That file does not
exist yet. `.specify/presets/taskstoissues-jira/templates/jira.example.yml` shows the format.
