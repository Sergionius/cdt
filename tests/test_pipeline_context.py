import json
from pathlib import Path

import pytest
import typer

from cdt.artifacts import ArtifactKind, BuildArtifact
from cdt.pipeline import PipelineContext, PipelineExecutor
from cdt.pipeline.config import ConfiguredStep, resolve_value
from cdt.pipeline.registry import _clear_steps_for_tests
from cdt.pipeline.values import ScopedValues
from cdt.runner import CommandRunner
from cdt.sdk import step as sdk_step


def setup_function():
    _clear_steps_for_tests()


def teardown_function():
    _clear_steps_for_tests()


def _ctx(tmp_path: Path, env: dict[str, str] | None = None) -> PipelineContext:
    return PipelineContext(cwd=tmp_path, env=env or {}, runner=CommandRunner())


def test_context_constructor_keeps_public_keyword_contract(tmp_path):
    ctx = PipelineContext(
        cwd=tmp_path,
        env={"TOKEN": "s3cret"},
        runner=CommandRunner(),
        values={"root": "1"},
        inputs={"version": "0.1.0"},
        pipeline_name="demo",
        run_id="run-1",
    )

    assert ctx.cwd == tmp_path
    assert ctx.env == {"TOKEN": "s3cret"}
    assert ctx.pipeline_name == "demo"
    assert ctx.run_id == "run-1"
    # A plain mapping passed as values is upgraded to ScopedValues in place.
    assert isinstance(ctx.values, ScopedValues)
    assert dict(ctx.values) == {"root": "1"}
    assert ctx.inputs == {"version": "0.1.0"}
    # Unset lifecycle fields keep their documented defaults.
    assert ctx.ids == []
    assert ctx.artifacts == {}
    assert ctx.completed_steps == []
    assert ctx.skipped_steps == []
    assert ctx.status_file is None
    assert ctx.mirror_status_file is None
    assert ctx.run_dir is None
    assert ctx.current_step is None
    assert ctx.failed_step is None
    assert ctx.error is None
    assert ctx.started_at is None
    assert ctx.finished_at is None
    assert ctx.rolled_back is False
    assert ctx.skip_completed is False
    assert ctx.resume_from is None


def test_custom_step_uses_public_context_contract(tmp_path):
    """A custom step may read and assign public fields directly, mutate
    collections in place and call context methods — all on the same live
    instance the executor and status writer see."""
    artifact = BuildArtifact(ArtifactKind.IPA, tmp_path / "app.ipa", "Probe IPA")
    seen = {}

    @sdk_step("contract.probe")
    def probe(ctx) -> None:
        seen["pipeline"] = ctx.pipeline_name
        ctx.old_version = "1.0.0+1"
        ctx.new_version = "1.1.0+2"
        ctx.inputs = {"channel": "beta"}
        ctx.values["marker"] = "set-by-step"
        ctx.completed_steps.append("hand-written")
        ctx.register_artifact("probe", artifact)
        seen["artifact"] = ctx.artifact("probe")
        seen["redacted"] = ctx.redact("token s3cret-value tail")
        seen["env"] = ctx.env_value("PROBE_TOKEN")
        seen["path"] = ctx.project_path("sub/dir")

    ctx = PipelineContext(
        cwd=tmp_path,
        env={"TOKEN": "s3cret-value", "PROBE_TOKEN": "probe-token"},
        runner=CommandRunner(),
        pipeline_name="demo",
    )
    PipelineExecutor().run([ConfiguredStep("contract.probe", {}, "0")], ctx)

    assert seen["pipeline"] == "demo"
    assert seen["artifact"] is artifact
    assert seen["redacted"] == "token *** tail"
    assert seen["env"] == "probe-token"
    assert seen["path"] == tmp_path / "sub" / "dir"
    # Step mutations stay visible on the same context instance.
    assert ctx.old_version == "1.0.0+1"
    assert ctx.new_version == "1.1.0+2"
    assert ctx.inputs == {"channel": "beta"}
    assert dict(ctx.values) == {"marker": "set-by-step"}
    assert ctx.completed_steps == ["hand-written", "0"]
    assert ctx.artifacts["probe"] is artifact


def test_values_mapping_and_worker_scope_cleanup(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    ctx = PipelineContext(cwd=tmp_path, env={}, runner=CommandRunner(), values={"root": "yes"})

    def worker():
        with pytest.raises(RuntimeError), ctx.values.scope("0/0", {"local": "yes"}):
            ctx.values.setdefault("new", "value")
            assert ctx.values.copy() == {"local": "yes", "new": "value"}
            ctx.values.clear()
            raise RuntimeError("failure")
        assert dict(ctx.values) == {"root": "yes"}
        assert ctx.values.branch_id is None

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(worker).result()
        pool.submit(worker).result()
    assert ctx.values.pop("root") == "yes"
    assert ctx.values == {}


def test_context_stores_versions_and_artifacts(tmp_path):
    ctx = _ctx(tmp_path)
    artifact = BuildArtifact(ArtifactKind.IPA, tmp_path / "app.ipa", "App IPA")

    ctx.old_version = "1.2.3+4"
    ctx.new_version = "1.2.3+5"
    ctx.register_artifact("ipa", artifact)

    assert ctx.old_version == "1.2.3+4"
    assert ctx.new_version == "1.2.3+5"
    assert ctx.artifact("ipa") == artifact


def test_context_reads_required_env_with_fallback(tmp_path):
    ctx = _ctx(tmp_path, {"NATIVE_TEST_SCHEME": "Runner"})

    assert ctx.require_env("IOS_TEST_SCHEME", "NATIVE_TEST_SCHEME") == "Runner"


def test_context_required_env_uses_primary_key_in_error(tmp_path):
    ctx = _ctx(tmp_path)

    with pytest.raises(typer.BadParameter, match="Missing IOS_TEST_SCHEME"):
        ctx.require_env("IOS_TEST_SCHEME", "NATIVE_TEST_SCHEME")


def test_context_resolves_project_relative_path(tmp_path):
    ctx = _ctx(tmp_path)

    assert ctx.project_path("ios/Runner") == tmp_path / "ios" / "Runner"


def test_context_errors_when_artifact_is_missing(tmp_path):
    ctx = _ctx(tmp_path)

    with pytest.raises(typer.BadParameter, match="Missing pipeline artifact: ipa"):
        ctx.artifact("ipa")


def test_resolve_value_interpolates_inputs(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.inputs = {"version": "0.5.2"}

    assert resolve_value("${inputs.version}", ctx) == "0.5.2"
    assert resolve_value("v${inputs.version}", ctx) == "v0.5.2"


def test_resolve_value_missing_input_errors_clearly(tmp_path):
    ctx = _ctx(tmp_path)

    with pytest.raises(typer.BadParameter, match="Missing pipeline input: version"):
        resolve_value("${inputs.version}", ctx)


def test_plugin_field_mutations_are_reflected_in_status_and_rollback(tmp_path):
    """Direct public-field mutation by a plugin step lands in the next status
    payload and in rollback bookkeeping on the same live context instance."""
    target = tmp_path / "release-file.txt"
    target.write_text("original", encoding="utf-8")
    status = tmp_path / "status.json"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ctx = PipelineContext(cwd=tmp_path, env={}, runner=CommandRunner(), run_dir=run_dir, status_file=status)

    # What a custom step may do without any context API beyond public fields.
    ctx.old_version = "1.2.3+4"
    ctx.completed_steps.append("hand-written")
    ctx.register_rollback_file(target)
    target.write_text("modified", encoding="utf-8")

    ctx.write_status("running")
    payload = json.loads(status.read_text(encoding="utf-8"))
    assert payload["old_version"] == "1.2.3+4"
    assert payload["completed_steps"] == ["hand-written"]
    assert payload["rolled_back"] is False

    # The on-disk snapshot copy is best-effort but written next to the run.
    snapshot_files = list((run_dir / "snapshots").iterdir())
    assert len(snapshot_files) == 1
    assert snapshot_files[0].name.endswith("release-file.txt")
    assert snapshot_files[0].read_bytes() == b"original"

    restored = ctx.perform_rollback()
    assert restored == [target.resolve()]
    assert target.read_text(encoding="utf-8") == "original"
    assert ctx.rolled_back is True
    assert not ctx.rollback_pending

    ctx.write_status("failed")
    assert json.loads(status.read_text(encoding="utf-8"))["rolled_back"] is True


def test_register_rollback_file_rejects_missing_file(tmp_path):
    ctx = _ctx(tmp_path)

    with pytest.raises(typer.BadParameter, match="Cannot snapshot missing release file"):
        ctx.register_rollback_file(tmp_path / "absent.txt")
    assert ctx._rollback_snapshots == {}
    assert not ctx.rollback_pending
