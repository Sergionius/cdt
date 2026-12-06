# Architecture

CDT ships and installs as one Python package (`cdt-release`, one pipx
installation, one `cdt` entry point). Internally the pipeline implementation is
split into modules with explicit responsibilities and one-way dependencies, so
individual parts can be changed and tested without rewriting related
subsystems. This page maps each area to its owning modules and states the
rules for placing new logic. The stated boundaries are enforced by
`tests/test_architecture.py` with small AST-based import checks.

## Dependency direction

Dependencies point one way, from entry points towards static description:

```text
CLI / entry points → orchestration → configured execution → static description
```

- Entry points (`cdt/cli_commands/`, `cdt/capture_run.py`,
  `cdt/agent_release_worker.py`) may import the layers below them.
- Orchestration (`cdt/pipeline/runner.py`, `cdt/pipeline/lifecycle.py`) imports
  preparation, resume, executor and context — and nothing imports the runner
  back: `lifecycle.py` never imports `runner`.
- Configured execution (`cdt/pipeline/configured.py`,
  `cdt/pipeline/executor.py`) imports the registry, static specs and
  conditions. The executor never imports the YAML-parsing `config` module.
- Static description (`cdt/pipeline/specs.py`, `cdt/pipeline/conditions.py`,
  `cdt/pipeline/policy.py`) imports nothing from runtime modules, run records
  or the CLI.
- Context helper modules (`cdt/pipeline/status.py`, `cdt/pipeline/rollback.py`,
  `cdt/pipeline/timing.py`) work on data handed to them or on the live context
  (a type-only import) and never import the orchestrator, the executor or the
  CLI.
- `cdt/run_output.py` and `cdt/capture_run.py` stay independent of
  `cdt.pipeline` and the CLI: output logging and capture orchestration are
  separate concerns from pipeline execution.

`typer.BadParameter` remains the user-facing error type in preflight,
validation, resume and CLI-adjacent modules; fully replacing Typer internals is
explicitly out of scope.

## Module map

### Static pipeline description (no runtime imports)

- `cdt/pipeline/specs.py` — spec dataclasses (`StepSpec`, `SequenceSpec`,
  `ParallelSpec`, `InputSpec`, `PipelineSpec`, `PipelineConfig`) and union
  types; pure data, no behavior over runtime state.
- `cdt/pipeline/policy.py` — `RetryPolicy`, the retry loop and the
  `RetryableStepError` retry-safety contract.
- `cdt/pipeline/conditions.py` — validation and evaluation of `when` input
  conditions; the single definition of the input-name pattern.
- `cdt/pipeline/config.py` — YAML parsing, `plugins:` loading and pipeline
  input parsing; re-exports the models and runtime names moved to
  `specs`/`conditions`/`configured` so old import paths keep working.
- `cdt/pipeline/validation.py`, `cdt/pipeline/planning.py`,
  `cdt/pipeline/preflight.py` — static validation, plan/inspection output and
  preflight checks over specs. Planning and preflight never execute steps.

### Configured execution

- `cdt/pipeline/registry.py` — the global step registry and step metadata.
- `cdt/pipeline/configured.py` — `ConfiguredStep`: builds the runtime step tree
  from specs, resolves and interpolates options, owns retry attempts, timeouts
  and build-timing boundaries. Step IDs stay stable; every retry attempt gets a
  fresh step instance.
- `cdt/pipeline/executor.py` — executes sequential and parallel groups against
  a context, including resume skipping and incomplete-group reporting.
- `cdt/pipeline/step.py` — the `Step` protocol.

### Preparation and resume

- `cdt/pipeline/preparation.py` — `prepare_pipeline()`: load config, register
  built-ins, import the explicitly listed plugins, select the pipeline,
  validate it and its inputs, and build the runtime tree. Side-effect free: no
  run records, no step execution, no automatic plugin discovery. Returns a
  typed `PreparedPipeline` result instead of globals.
- `cdt/pipeline/resume.py` — resume selector resolution (`name`, id,
  `name@id`), restored status loading and validation of restored inputs, step
  IDs, artifacts and the values checkpoint.

### Run state and context operations

- `cdt/pipeline/context.py` — `PipelineContext`, the single source of mutable
  run state; see [State ownership](#state-ownership).
- `cdt/pipeline/values.py` — `ScopedValues`: root values plus branch-local
  values and checkpoint storage for parallel groups.
- `cdt/pipeline/status.py` — status payload construction, recursive checkpoint
  redaction/sanitization and atomic writes of the primary and mirror status
  files.
- `cdt/pipeline/rollback.py` — file snapshot naming, capture, persistence and
  restoration, plus closing the release rollback boundary.
- `cdt/pipeline/timing.py` — build timing start/finish and the shared
  wall-clock/monotonic helpers.

### Run records, logs and lifecycle

- `cdt/runs.py` — run record storage, history search, project/run locks;
  compatible re-export of `RunOutputRecorder`.
- `cdt/run_output.py` — `RunOutputRecorder` and the tee stream: streaming
  redaction, thread-safe writing, terminal restoration, idempotent close.
- `cdt/pipeline/lifecycle.py` — run record creation/reuse and direct-run
  resource ownership: PID file, per-run lifecycle lock, recorder, exit code and
  the follow-up auto-prune. See [Resource ownership](#resource-ownership).
- `cdt/retention.py` — retention plan/execution and `run_auto_prune`.

### Orchestration and entry points

- `cdt/pipeline/runner.py` — `run_configured_pipeline()`: sequential
  coordination of preparation → lifecycle → context creation → resume
  restoration → executor → rollback. Keeps the `_restore_resume_status()`
  compatibility wrapper.
- `cdt/capture_run.py` — capture orchestration: capture record creation,
  manifest/child argv assembly, child launch through `cdt/foreground_run.py`
  and record finalization. Returns an outcome object; never raises
  `typer.Exit`.
- `cdt/foreground_run.py` — POSIX capture primitives and bounded signal
  escalation; an independent contract, not coupled to `cdt.pipeline`.
- `cdt/agent_release_worker.py` — the detached worker; an independent contract.
- `cdt/cli_commands/` — argument parsing, flag validation, production
  confirmation, user-facing presentation and notifications.
- `cdt/steps/` and `cdt/services/` — step implementations and provider
  integrations; they consume `cdt.sdk` and are outside the pipeline core.

## Compatible facades

Existing import paths keep working through thin re-exports; the implementation
lives in exactly one place:

- `cdt.sdk` — the supported plugin surface (see
  [Plugin stability](#plugin-stability)); `cdt.sdk.PipelineContext` is
  `cdt.pipeline.context.PipelineContext`.
- `cdt.pipeline` — re-exports `PipelineContext`, `PipelineExecutor`,
  `SequentialStepGroup`, `ParallelStepGroup`, `Step` and the registry
  functions.
- `cdt.runs.RunOutputRecorder` — re-export of `cdt.run_output.RunOutputRecorder`.
- `cdt.pipeline.config` — re-exports the spec, condition and configured-step
  names moved to `cdt.pipeline.specs` / `conditions` / `configured`.
- `cdt.pipeline.runner._restore_resume_status` — thin wrapper over
  `cdt.pipeline.resume.restore_resume_status`.

The new internal modules (`specs`, `conditions`, `configured`, `preparation`,
`resume`, `status`, `rollback`, `timing`, `lifecycle`, `run_output`,
`capture_run`) are implementation details: they do not extend the public SDK
and their names may change without a compatibility window.

## Plugin stability

`cdt.sdk` is the supported surface for custom steps: `@step`, `StepMetadata`
and the related metadata types, `RetryableStepError`, and `PipelineContext`.
Old plugin packages keep working without changes, and the installation paths
plus the `plugins:` list format in `cdt.yaml` are unchanged. New internal
modules do not extend the public SDK. See
[Reusable Python step plugins](plugins.md) for the full plugin contract.

## Placing new logic

- New step option fields or pipeline syntax → `specs.py` plus `config.py`
  (parsing) and `validation.py`; input conditions stay in `conditions.py`.
- New checks that must run before execution → `validation.py`, `preflight.py`
  or `planning.py`.
- New runtime step mechanics (retry, timeout, interpolation) → `configured.py`;
  group execution semantics → `executor.py`.
- Anything that reads or changes run state → a method on `PipelineContext`,
  delegating mechanics to `status.py` / `rollback.py` / `timing.py`; never keep
  a second copy of artifacts, timing, rollback or checkpoint state.
- Run record, lock, log or retention mechanics → `runs.py`, `run_output.py`,
  `lifecycle.py`, `retention.py`.
- Capture behavior → `capture_run.py` / `foreground_run.py`; do not couple
  these modules to `cdt.pipeline`.
- CLI presentation and confirmation stay in `cdt/cli_commands/`; orchestration
  modules return outcomes and raise ordinary errors, not `typer.Exit`.

New modules go below the layer that needs them and must not create back-edges;
`pytest tests/test_architecture.py` fails on violations. Its rules cover only
these established boundaries — they are not a general architecture analyzer.

## State ownership

`PipelineContext` is the single source of mutable run state: registered
artifacts, scoped values and parallel-branch checkpoints (through
`ScopedValues`), the rollback snapshot registry, build timings and step
decisions. The helper modules (`status.py`, `rollback.py`, `timing.py`) keep no
second copies of this state — they receive the data or the live context and
only carry out the mechanics, while the context's public methods remain the
coordination point. A plugin that assigns or mutates a public context field
therefore always affects the subsequent status payload and rollback, without a
synchronization step.

One shared re-entrant lock (`RLock`) inside the context serializes state
transitions of parallel steps together with status and checkpoint writes: a
status payload is built only inside the critical section that produced the
state it describes, so snapshots are never taken outside it and parallel
branch updates stay consistent with the checkpoint that records them.

## Resource ownership

Every real execution creates exactly one run record, and exactly one process
owns it. Owners differ by start mode; child processes never create additional
records and never acquire the owner's lock.

- **Direct run** (`cdt run <pipeline>`): the owning process writes the PID
  file, holds the per-run lifecycle lock until status, exit code and log are
  final, installs the `RunOutputRecorder`, writes the exit code and triggers
  exactly one follow-up auto-prune (`lifecycle.py::RunOwnership`). The release
  order is part of the contract: close the recorder (the log becomes final and
  the terminal streams are restored) → release the lifecycle lock → auto-prune
  once. Every step is best-effort and never replaces the original run outcome
  with a cleanup error.
- **Foreground capture** (`cdt run <pipeline> --capture-output`): the
  supervisor parent (`capture_run.py`) creates the record, owns the PID file
  and the lifecycle lock, and finalizes the record — including downgrading an
  incomplete capture to `failed`. The supervised child reuses the existing
  record, writes no exit code, installs no recorder and prunes nothing.
- **Detached execution** (`cdt agent-release start`): the detached worker child
  runs as the owner of its record — PID file, exit code and the combined
  redacted log are its responsibility; the `agent-release start` CLI process
  creates no second record and holds no run lock.

The auto-prune pass runs exactly once per run, by the owner, only after final
status/exit code/log.
