import json
import shlex

import pytest
from typer.testing import CliRunner

from cdt import __version__
from cdt.cli import app
from cdt.pipeline.context import PipelineContext
from cdt.pipeline.registry import _clear_steps_for_tests
from cdt.pipeline.runner import run_configured_pipeline
from cdt.recovery import diagnose_recovery
from cdt.recovery_evidence import config_digest, recovery_evidence
from cdt.runner import CommandRunner
from cdt.runs import create_run, read_json, write_exit_code, write_json_atomic


@pytest.fixture
def record(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "version: 1\npipelines:\n  test:\n    inputs:\n      value: {}\n"
        "    steps:\n      - python.ruff_check\n      - github.wait_release\n"
    )
    paths = create_run(tmp_path, "test", inputs={"value": "a b'c"}, ids=["TASK-1"])
    manifest = read_json(paths.manifest)
    manifest["git_commit"] = "abc123"
    write_json_atomic(paths.manifest, manifest)
    paths.pid.write_text("99999\n")
    write_exit_code(paths.exit, 1)
    ctx = PipelineContext(
        cwd=tmp_path,
        env={},
        runner=CommandRunner(),
        pipeline_name="test",
        run_id=paths.run_id,
        inputs={"value": "a b'c"},
        status_file=paths.status,
        recovery_evidence=recovery_evidence(tmp_path, config_digest(tmp_path), resumed=False),
    )
    ctx.step_decisions = {"0": "run", "1": "run"}
    ctx.mark_status_failed("0", "lint failed")
    monkeypatch.setattr("cdt.recovery._git_value", lambda *args: "abc123")

    def dead(*args):
        raise ProcessLookupError

    monkeypatch.setattr("cdt.recovery.os.kill", dead)
    return paths


def change(paths, **changes):
    payload = read_json(paths.status)
    payload.update(changes)
    write_json_atomic(paths.status, payload)


def diagnose(tmp_path, paths):
    return diagnose_recovery(tmp_path, {}, run_id=paths.run_id)


def test_ready_preserves_inputs_ids_and_has_no_writes(tmp_path, record, monkeypatch):
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    monkeypatch.setattr(CommandRunner, "run", lambda *a, **k: pytest.fail("must not execute"))
    report = diagnose(tmp_path, record)
    assert report["status"] == "ready", report
    assert report["argv"] == shlex.split(report["command"])
    assert "value=a b'c" in report["argv"]
    assert "TASK-1" in report["argv"]
    assert "--skip-completed" in report["argv"]
    assert "--confirm" not in report["argv"]
    assert "--resume-from" not in report["argv"]
    assert len(report["remaining_steps"]) == 2
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_cli_json_and_human(tmp_path, record):
    result = CliRunner().invoke(app, ["recover", record.run_id, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "ready"
    result = CliRunner().invoke(app, ["recover", "--pipeline", "test"])
    assert result.exit_code == 0
    assert "Suggested command (not executed)" in result.stdout
    assert "Run status: failed | Exit code: 1" in result.stdout


@pytest.mark.parametrize(
    "updates,code",
    [
        ({"recovery_evidence": {}}, "missing_evidence"),
        ({"rolled_back": True}, "rolled_back"),
        ({"completed_steps": ["x"]}, "invalid_progress"),
        ({"completed_steps": ["0", "0"]}, "invalid_progress"),
        ({"failed_step": "99"}, "invalid_failure"),
        ({"failed_step": "1"}, "ambiguous_progress"),
        ({"step_decisions": {}}, "decisions_changed"),
        ({"running_steps": ["0"]}, "ambiguous_progress"),
        ({"values_state": {}}, "invalid_checkpoint"),
        ({"artifacts": [{}]}, "invalid_artifacts"),
        ({"inputs": {"value": "different"}}, "invalid_inputs"),
        ({"status": "running"}, "ambiguous_outcome"),
        ({"run_id": "different"}, "record_mismatch"),
    ],
)
def test_fail_closed(tmp_path, record, updates, code):
    change(record, **updates)
    report = diagnose(tmp_path, record)
    assert report["status"] == "blocked"
    assert report["blockers"][0]["code"] == code
    assert report["command"] is report["argv"] is None


@pytest.mark.parametrize(
    "key,value,code",
    [
        ("config_sha256", "bad", "config_changed"),
        ("cdt_version", "old", "version_changed"),
        ("resumed", True, "resumed_run"),
    ],
)
def test_invalid_evidence(tmp_path, record, key, value, code):
    evidence = read_json(record.status)["recovery_evidence"]
    evidence[key] = value
    change(record, recovery_evidence=evidence)
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == code


def test_changed_config_and_head(tmp_path, record, monkeypatch):
    monkeypatch.setattr("cdt.recovery._git_value", lambda *a: "other")
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "source_changed"
    (tmp_path / "cdt.yaml").write_text("changed")
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "config_changed"


def test_changed_during_preparation(tmp_path):
    (tmp_path / "cdt.yaml").write_text("before")
    before = config_digest(tmp_path)
    (tmp_path / "cdt.yaml").write_text("after")
    assert recovery_evidence(tmp_path, before, resumed=False)["config_sha256"] is None


@pytest.mark.parametrize(
    "mode,code",
    [
        ("alive", "active_run"),
        ("denied", "unknown_liveness"),
        ("missing", "unknown_liveness"),
        ("bad", "unknown_liveness"),
    ],
)
def test_liveness(tmp_path, record, monkeypatch, mode, code):
    if mode == "alive":
        monkeypatch.setattr("cdt.recovery.os.kill", lambda *a: None)
    elif mode == "denied":

        def denied(*a):
            raise PermissionError

        monkeypatch.setattr("cdt.recovery.os.kill", denied)
    elif mode == "missing":
        record.pid.unlink()
    else:
        record.pid.write_text("not a pid")
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == code


def update_config(tmp_path, record, text):
    (tmp_path / "cdt.yaml").write_text(text)
    change(record, recovery_evidence=recovery_evidence(tmp_path, config_digest(tmp_path), resumed=False))


def test_plugins_never_imported(tmp_path, record):
    (tmp_path / "evil.py").write_text("raise RuntimeError('must not import')")
    update_config(
        tmp_path, record, "version: 1\nplugins: [evil]\npipelines:\n  test:\n    steps: [python.ruff_check]\n"
    )
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "plugins_require_review"


def test_groups_blocked(tmp_path, record):
    update_config(
        tmp_path,
        record,
        "version: 1\npipelines:\n  test:\n    steps:\n      - parallel:\n          steps: [python.ruff_check]\n",
    )
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "groups_require_review"


def test_unsafe_failure_no_command(tmp_path, record):
    text = (tmp_path / "cdt.yaml").read_text().replace("python.ruff_check", "notify.webhook")
    update_config(tmp_path, record, text)
    report = diagnose(tmp_path, record)
    assert report["blockers"][0]["code"] == "uncertain_side_effects"
    assert report["command"] is None


def test_completed_prefix_and_production_confirmation(tmp_path, record):
    text = (tmp_path / "cdt.yaml").read_text().replace("    inputs:", "    risk: production\n    inputs:")
    update_config(tmp_path, record, text)
    change(record, failed_step="1", completed_steps=["0"])
    report = diagnose(tmp_path, record)
    assert report["status"] == "ready", report
    assert report["requires_confirmation"] is True
    assert "--confirm" not in report["argv"]
    assert report["remaining_steps"] == [{"step_id": "1", "name": "github.wait_release"}]


def test_missing_artifact_and_redacted_checkpoint(tmp_path, record):
    change(record, artifacts=[{"name": "ipa", "kind": "ipa", "path": str(tmp_path / "missing.ipa")}])
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "missing_artifacts"
    change(record, artifacts=[], values_state={"version": 1, "restorable": False, "root": {}, "groups": {}})
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "invalid_checkpoint"


def test_redacts_error_and_blocks_secret_command(tmp_path, record):
    secret = "a b'c"
    change(record, error=f"failure TOKEN={secret}")
    report = diagnose_recovery(tmp_path, {"API_TOKEN": secret}, run_id=record.run_id)
    assert report["status"] == "blocked"
    assert secret not in json.dumps(report)
    assert report["command"] is None


def test_terminal_success_and_missing_exit(tmp_path, record):
    change(record, status="success")
    write_exit_code(record.exit, 0)
    assert diagnose(tmp_path, record)["status"] == "complete"
    record.exit.unlink()
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "unfinished_run"


def test_missing_corrupt_and_mismatched_selection(tmp_path, record):
    assert diagnose_recovery(tmp_path, {}, run_id="missing")["status"] == "blocked"
    assert diagnose_recovery(tmp_path, {}, run_id=record.run_id, pipeline="other")["status"] == "blocked"
    record.status.write_text("{")
    result = CliRunner().invoke(app, ["recover", record.run_id, "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["command"] is None


def test_suggested_argv_is_accepted_by_cli(tmp_path, record, monkeypatch):
    report = diagnose(tmp_path, record)
    calls = []
    monkeypatch.setattr("cdt.cli_commands.run.run_configured_pipeline", lambda *a, **k: calls.append((a, k)))
    result = CliRunner().invoke(app, report["argv"][1:])
    assert result.exit_code == 0, result.output
    args, kwargs = calls[0]
    assert args[2] == "test"
    assert kwargs["inputs"] == {"value": "a b'c"}
    assert kwargs["ids"] == ["TASK-1"]
    assert kwargs["skip_completed"] is True
    assert kwargs["resume_status_file"] == record.status.resolve()


def test_conditional_prefix(tmp_path, record):
    update_config(
        tmp_path,
        record,
        "version: 1\npipelines:\n  test:\n    inputs:\n      value: {}\n    steps:\n"
        "      - step: notify.webhook\n        when: {input: value, equals: never}\n"
        "      - github.wait_release\n",
    )
    change(record, failed_step="1", step_decisions={"0": "skip", "1": "run"}, skipped_steps=["0"])
    report = diagnose(tmp_path, record)
    assert report["status"] == "ready", report
    assert report["remaining_steps"] == [{"step_id": "1", "name": "github.wait_release"}]


def test_symlink_record_rejected(tmp_path, record):
    original = record.status.read_bytes()
    record.status.unlink()
    other = tmp_path / "other.json"
    other.write_bytes(original)
    record.status.symlink_to(other)
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "unsafe_record_path"


def test_relative_artifact_rejected_even_when_it_exists(tmp_path, record):
    (tmp_path / "app.ipa").write_bytes(b"artifact")
    change(record, artifacts=[{"name": "ipa", "kind": "ipa", "path": "app.ipa"}])
    report = diagnose(tmp_path, record)
    assert report["blockers"][0]["code"] == "missing_artifacts"
    assert report["command"] is None


def test_run_directory_outside_project_rejected(tmp_path, record):
    outside = tmp_path / "outside-run"
    record.root.rename(outside)
    record.root.symlink_to(outside, target_is_directory=True)
    report = diagnose(tmp_path, record)
    assert report["blockers"][0]["code"] == "unsafe_record_path"
    assert report["command"] is None


def test_observed_config_race_blocks_advice(tmp_path, record, monkeypatch):
    original = config_digest(tmp_path)
    hashes = iter([original, "changed"])
    monkeypatch.setattr("cdt.recovery.config_digest", lambda cwd: next(hashes))
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "record_changed"


def test_safe_risk_does_not_make_notification_repeatable(tmp_path, record):
    text = (tmp_path / "cdt.yaml").read_text().replace("python.ruff_check", "notify.success")
    update_config(tmp_path, record, text)
    assert diagnose(tmp_path, record)["blockers"][0]["code"] == "uncertain_side_effects"


def test_new_real_run_records_evidence(tmp_path):
    (tmp_path / "cdt.yaml").write_text("version: 1\npipelines:\n  test:\n    steps: [python.ruff_check]\n")

    class OkRunner(CommandRunner):
        def run(self, *args, **kwargs):
            return 0

    try:
        run_id = run_configured_pipeline(tmp_path, {}, "test", runner=OkRunner())
    finally:
        _clear_steps_for_tests()
    saved = read_json(tmp_path / ".cdt" / "runs" / run_id / "status.json")
    assert saved["recovery_evidence"] == {
        "version": 1,
        "config_sha256": config_digest(tmp_path),
        "cdt_version": __version__,
        "resumed": False,
    }
