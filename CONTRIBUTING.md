# Contributing to CDT

## Setup

```bash
git clone https://github.com/Sergionius/cdt.git
cd cdt
python -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
```

## Checks

Run before opening a pull request:

```bash
.venv/bin/ruff check .
.venv/bin/python -m mypy cdt
.venv/bin/pytest -q
.venv/bin/pytest --cov=cdt --cov-report=term
.venv/bin/python -m build
.venv/bin/twine check dist/*
```

Mypy checks the whole `cdt` package, including bodies of unannotated functions (`check_untyped_defs`); full `strict` mode is not required. Do not exclude internal modules and do not add global `ignore_errors` or `ignore_missing_imports`; exceptions for genuinely untyped third-party libraries stay limited to their modules in `pyproject.toml` and are documented there. Unused `# type: ignore` comments are reported and must be removed.

Changes to the CLI should include tests for both readable human output and structured JSON where applicable. Release execution changes should cover failure, interruption, status persistence, and production confirmation.

## Time in tests

Unit tests must stay deterministic with respect to time: calendar expectations are never computed from real clocks, and unit tests never wait for real time to pass.

- Pass a fixed moment through the production `now`/`now_value` parameters where they exist (for example `build_retention_plan` and `run_auto_prune`).
- When a path has no injection point, patch the clock in the consumer module with the `freeze_datetime` fixture from `tests/conftest.py` (for example `cdt.retention` during its pre-deletion recheck, `cdt.runs` record creation, and the `history prune` CLI).
- For deadlines and monotonic waits use the `managed_clock` fixture and `advance()` it instead of sleeping.
- Within one scenario keep every clock aligned — record creation, retention planning, and the re-check before deletion must never mix fixed dates with real ones.
- The fixtures in `tests/conftest.py` (`fixed_now`, `managed_clock`, `freeze_datetime`) are opt-in; nothing is `autouse`.

Worked example: the retention scenarios in `tests/test_retention.py` seed records relative to the shared fixed moment and `test_retention_decisions_are_independent_of_the_calendar_date` runs the same scenario for fixed dates in different years and near day boundaries — identical relative record ages always produce identical deletion decisions.

Exception: integration checks that drive real child processes (for example `tests/test_foreground_run.py` and `tests/test_agent_first.py`) keep real monotonic timers and waits; the unit-test rules above do not apply to them.

A narrow static guard backs the direct part of this rule: `pytest tests/test_architecture.py` scans every Python file under `tests/` and fails on direct `datetime.now`, `datetime.utcnow`, and `date.today` calls that resolve to the real `datetime` module classes, including ordinary import aliases (`from datetime import datetime as dt`, `import datetime as dtm`, and so on). The check covers all test code — helpers, fixtures and modules alike, not only calls written inside assertions — and its failure message points at the offending `path:line`. It deliberately does not flag arbitrary functions that merely share the name `now`, fake-clock classes and their methods, method definitions, comments, strings, locally rebound names, or the real monotonic timers of the process integration tests. This is a guard against the most common direct clock reads, not a full dataflow analysis: reads that do not take these call forms (for example calendar arithmetic on `time.time()`) stay out of its reach.

## Architecture

The pipeline implementation is split into modules with explicit responsibilities and one-way dependencies; [docs/architecture.md](docs/architecture.md) maps each area to its owning module and states where new logic belongs. `pytest tests/test_architecture.py` enforces the established import boundaries: static description stays independent of runtime and CLI, context helper modules stay independent of the orchestrator, the executor never imports the YAML config module, and capture orchestration stays independent of the CLI and pipeline. It also carries the narrow time-hygiene rule over the test tree described in the "Time in tests" section. Place new code below the layer that needs it and do not introduce back-edges.

## Design expectations

- Keep `cdt run <pipeline>` simple for direct human use.
- Keep agent interfaces structured and low-noise.
- Preserve explicit, reviewable `cdt.yaml` behavior.
- Do not add network services or persistent infrastructure without a demonstrated requirement.
- Never include credentials, signing material, or real application artifacts in fixtures.
- Update README, relevant docs, examples, JSON Schema, and changelog together.

## Pull requests

Use a short intent-based branch name such as `feature/run-history` or `fix/stale-run-status`. Keep each pull request focused and describe behavior changes, safety implications, tests, and compatibility considerations.

Report security vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
