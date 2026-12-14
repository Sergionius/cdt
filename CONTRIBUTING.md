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
.venv/bin/pytest -q --cov=cdt --cov-report=term
.venv/bin/python -m build
.venv/bin/twine check dist/*
```

Mypy checks the whole `cdt` package, including bodies of unannotated functions (`check_untyped_defs`); full `strict` mode is not required. Do not exclude internal modules and do not add global `ignore_errors` or `ignore_missing_imports`; exceptions for genuinely untyped third-party libraries stay limited to their modules in `pyproject.toml` and are documented there. Unused `# type: ignore` comments are reported and must be removed.

Changes to the CLI should include tests for both readable human output and structured JSON where applicable. Release execution changes should cover failure, interruption, status persistence, and production confirmation.

PRs run pytest on Linux and macOS with Python 3.10 and 3.13; pushes to main also cover 3.11 and 3.12. CI builds one wheel and tests its installation in every environment. Mypy runs on both operating systems with Python 3.10.

Before adding a test, identify the regression it catches. Keep option and schema details in step tests, and use CLI tests for command behavior and agreement with the bundled schema. Share cases for common logic, not for independent implementations of publication or recovery.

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

## Mutation spot-checks

Safety-critical logic in `cdt/redaction.py`, `cdt/pipeline/policy.py`, `cdt/pipeline/lifecycle.py`, `cdt/recovery.py` and `cdt/runs.py` is spot-checked by hand with semantic mutations. This is a manual recipe: no mutation tool or new dependency is added, there is no CI stage, and it never requires running a real release. A green typecheck or pytest run does not substitute for it.

Per session, pick 3–4 independent single-point mutations in the modules you changed (the worked examples below can be reused) and walk them one at a time, in this exact order:

1. Establish a green baseline: run the focused suite listed for the module and confirm it passes before touching anything.
2. Apply exactly one mutation — a small edit that changes behaviour, not the ability to import (flip a comparison, invert a guard condition, drop one clause of a guard, reorder two statements).
3. Rerun the focused suite and expect a meaningful failure in the scenario the mutation breaks.
4. Restore the mutation exactly: undo your own edit by hand (or `git checkout -- <file>` only when the file carries no other uncommitted work). Never discard unrelated changes by resetting the tree.
5. Rerun the focused suite and confirm it is green again before moving to the next mutation.

Judging the outcome:

- A syntax error or import error does not count as a caught semantic mutation: if the suite errors out instead of failing assertions, the mutation was invalid — fix the mutation, not the test, and repeat the step.
- A mutation that survives (the suite stays green) is a test gap: analyse which scenario is left unpinned and decide whether a regression test is warranted; do not silently accept the surviving mutant.

Worked examples — mutation, then the existing suite expected to fail:

- `cdt/redaction.py`: in `SecretRedactor.from_env` change `len(candidate) >= 4` to `len(candidate) > 4`, so 4-character secrets escape collection and redaction → `pytest tests/test_redaction.py` (e.g. `test_find_secrets_skips_short_values_and_matches_multiline_fragments`).
- `cdt/pipeline/policy.py`: in `run_with_retry_policy` change `if attempts >= policy.max_attempts:` to `if attempts > policy.max_attempts:`, so steps get one retry beyond the declared budget → `pytest tests/test_pipeline_executor.py` (e.g. `test_retry_attempts_are_bounded_and_exhaustion_is_terminal`).
- `cdt/pipeline/lifecycle.py`: in `RunOwnership.release` move `auto_prune_after_run(...)` above `release_run_lock(self.lock)`, so pruning runs while the lifecycle lock is still held and the just-finished run looks active during its own prune pass → `pytest tests/test_pipeline_executor.py tests/test_pipeline_resume.py` and `pytest tests/test_retention.py::test_run_modes_trigger_auto_prune_only_for_the_direct_owner`.
- `cdt/recovery.py`: in `_diagnose` drop the `not any(p.is_symlink() ...)` clause from the `_require(...)` path guard, so symlinked records are no longer blocked → `pytest tests/test_recovery.py` (e.g. `test_symlink_record_rejected`).
- `cdt/runs.py`: in `_effective_status` change the `ProcessLookupError` branch from `return "stale"` to `return "running"`, so a dead process without an exit file is reported as running → `pytest tests/test_run_record_regressions.py`.

The recipe only demonstrates that the existing suites still pin the safety behaviour; it produces no coverage or score metric.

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
