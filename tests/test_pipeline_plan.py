import json
import re
import sys

from typer.testing import CliRunner

from cdt.cli import app
from cdt.pipeline import preflight
from cdt.pipeline.registry import _clear_steps_for_tests

runner = CliRunner()
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _compact_visible_text(output: str) -> str:
    visible = ANSI_RE.sub("", output).translate({ord(ch): None for ch in "│╭─╮╰╯"})
    return re.sub(r"\s+", "", visible)


def test_planning_validation_and_preflight_import_static_definitions_directly():
    """Static payload builders resolve spec models and condition helpers from
    the static modules (specs, conditions), not through the YAML-parsing
    config module."""
    import cdt.pipeline.conditions as conditions_module
    import cdt.pipeline.planning as planning_module
    import cdt.pipeline.preflight as preflight_module
    import cdt.pipeline.specs as specs_module
    import cdt.pipeline.validation as validation_module

    assert planning_module.evaluate_condition is conditions_module.evaluate_condition
    for module in (planning_module, validation_module, preflight_module):
        assert module.ParallelSpec is specs_module.ParallelSpec
        assert module.SequenceSpec is specs_module.SequenceSpec
        assert module.PipelineConfig is specs_module.PipelineConfig
        assert module.PipelineItemSpec is specs_module.PipelineItemSpec
    assert validation_module.validate_condition is conditions_module.validate_condition
    assert validation_module.PipelineSpec is specs_module.PipelineSpec
    assert validation_module.StepSpec is specs_module.StepSpec


def test_conditional_plan_inputs_and_artifact_flow(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "version: 1\npipelines:\n  demo:\n    inputs: {deploy: {}, other: {}}\n    steps:\n"
        "      - parallel:\n          steps:\n            - sequence:\n                steps:\n"
        "                  - step: ios.flutter_build_ipa\n                    with: {artifact: ipa}\n"
        "                    when: {input: deploy, equals: 'yes'}\n"
        "      - appstore.upload_testflight: {artifact: ipa}\n"
    )
    for args, decision, missing in [
        ([], "unknown", True),
        (["--input", "other=x"], "skip", True),
        (["--input", "deploy=yes"], "run", False),
    ]:
        result = runner.invoke(app, ["pipeline", "plan", "demo", "--json", *args])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        leaf = payload["steps"][0]["steps"][0]["steps"][0]
        assert leaf["step_id"] == "0/0/0"
        assert leaf["decision"] == decision
        assert leaf["when"] == {"input": "deploy", "equals": "yes"}
        assert any(w["code"] == "missing_required_artifact" for w in payload["warnings"]) == missing
    dry = runner.invoke(app, ["run", "demo", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "skip" in dry.output and "when:" in dry.output
    assert not (tmp_path / ".cdt").exists()


def test_skipped_consumer_has_no_artifact_warning(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "version: 1\npipelines:\n  demo:\n    inputs: {deploy: {}}\n    steps:\n"
        "      - step: appstore.upload_testflight\n        with: {artifact: missing}\n"
        "        when: {input: deploy, equals: 'yes'}\n"
    )
    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json", "--input", "deploy=no"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["warnings"] == []


def test_preflight_recurses_conditional_sequence_inside_parallel(tmp_path, monkeypatch):
    from cdt.pipeline.builtins import register_builtin_steps
    from cdt.pipeline.config import load_pipeline_config

    (tmp_path / "cdt.yaml").write_text(
        "version: 1\npipelines:\n  demo:\n    inputs: {deploy: {}}\n    steps:\n"
        "      - parallel:\n          steps:\n            - sequence:\n                steps:\n"
        "                  - step: appstore.upload_testflight\n                    with: {artifact: ipa}\n"
        "                    when: {input: deploy, present: true}\n"
    )
    register_builtin_steps()
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: None)
    payload = preflight.preflight_payload(load_pipeline_config(tmp_path), "demo", {})
    assert payload["errors"] == []
    assert payload["missing_env"]
    assert payload["status"] == "error"


def setup_function():
    _clear_steps_for_tests()
    sys.modules.pop("cdt_steps.artifacts", None)
    sys.modules.pop("cdt_steps.side_effect", None)
    sys.modules.pop("cdt_steps.inputs_demo", None)
    sys.modules.pop("cdt_steps", None)


def teardown_function():
    _clear_steps_for_tests()
    sys.modules.pop("cdt_steps.artifacts", None)
    sys.modules.pop("cdt_steps.side_effect", None)
    sys.modules.pop("cdt_steps.inputs_demo", None)
    sys.modules.pop("cdt_steps", None)


def _write_inputs_project(tmp_path, monkeypatch) -> None:
    package = tmp_path / "cdt_steps"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "inputs_demo.py").write_text(
        "\n".join(
            [
                "from cdt.sdk import step",
                "",
                "@step('demo.echo_input')",
                "def echo_input(ctx, message: str):",
                "    (ctx.cwd / 'message.txt').write_text(message, encoding='utf-8')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "plugins:",
                "  - cdt_steps.inputs_demo",
                "pipelines:",
                "  demo:",
                "    inputs:",
                "      version:",
                "        required: true",
                "        pattern: '^\\d+\\.\\d+\\.\\d+$'",
                "    steps:",
                "      - demo.echo_input:",
                "          message: ${inputs.version}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))


def test_pipeline_plan_json_includes_risks_and_parallel_steps(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - flutter.pub_get",
                "      - parallel:",
                "          steps:",
                "            - ios.flutter_build_ipa:",
                "                artifact: ios_ipa",
                "            - android.build_aab:",
                "                artifact: android_aab",
                "      - appstore.upload_testflight:",
                "          artifact: ios_ipa",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["schema_version"] == 1
    assert payload["pipeline"] == "demo"
    assert payload["overall_risk"] == "upload"
    assert payload["errors"] == []
    assert payload["steps"][0]["step_id"] == "0"
    assert payload["steps"][0]["name"] == "flutter.pub_get"
    assert payload["steps"][0]["risk"] == "safe"
    assert "name" not in payload["steps"][0]["metadata"]
    assert "category" not in payload["steps"][0]["metadata"]
    assert "risk" not in payload["steps"][0]["metadata"]
    assert payload["steps"][1]["type"] == "parallel"
    assert payload["steps"][1]["step_id"] == "1"
    assert payload["steps"][1]["risk"] == "build"
    assert payload["steps"][1]["steps"][0]["step_id"] == "1/0"
    assert payload["steps"][1]["steps"][0]["artifact_flow"] == {
        "requires": [],
        "requires_names": [],
        "produces_names": ["ios_ipa"],
        "produces_types": ["ios_ipa"],
    }
    assert payload["steps"][1]["steps"][1]["artifact_flow"] == {
        "requires": [],
        "requires_names": [],
        "produces_names": ["android_aab"],
        "produces_types": ["android_aab"],
    }
    assert payload["steps"][2]["risk"] == "upload"
    assert payload["steps"][2]["artifact_flow"] == {
        "requires": [
            {"types": ["ios_ipa"], "mode": "all", "names": ["ios_ipa"]},
        ],
        "requires_names": ["ios_ipa"],
        "produces_names": [],
        "produces_types": ["upload_result"],
    }
    assert payload["warnings"] == []


def test_pipeline_plan_sequence_exposes_nested_ids_and_sequential_artifact_flow(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  prod:",
                "    steps:",
                "      - parallel:",
                "          steps:",
                "            - ios.flutter_build_ipa: {artifact: ios_ipa}",
                "            - sequence:",
                "                steps:",
                "                  - android.build_aab: {artifact: android_aab}",
                "                  - artifact.copy_to_downloads: {artifact: android_aab}",
                "                  - android.build_apk: {artifact: android_apk}",
                "                  - artifact.copy_to_downloads: {artifact: android_apk}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "prod", "--json"])
    payload = json.loads(result.output)
    android = payload["steps"][0]["steps"][1]

    assert result.exit_code == 0
    assert android["type"] == "sequence"
    assert android["step_id"] == "0/1"
    assert [step["step_id"] for step in android["steps"]] == ["0/1/0", "0/1/1", "0/1/2", "0/1/3"]
    assert payload["warnings"] == []


def test_pipeline_plan_json_reports_unknown_step(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - missing.step",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 1
    assert payload["overall_risk"] == "custom"
    assert payload["errors"][0]["code"] == "unknown_step"
    assert payload["steps"][0]["name"] == "missing.step"
    assert payload["steps"][0]["risk"] == "custom"


def test_pipeline_plan_marks_plugin_step_as_custom(tmp_path, monkeypatch):
    package = tmp_path / "cdt_steps"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "side_effect.py").write_text(
        "\n".join(
            [
                "from pathlib import Path",
                "from cdt.sdk import step",
                "",
                "@step('demo.touch')",
                "def touch(ctx, output: str):",
                "    Path(output).write_text('executed', encoding='utf-8')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "plugins:",
                "  - cdt_steps.side_effect",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - demo.touch:",
                "          output: touched.txt",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["overall_risk"] == "custom"
    assert payload["steps"][0]["name"] == "demo.touch"
    assert payload["steps"][0]["metadata"]["plugin"] is True
    assert payload["warnings"][0]["code"] == "custom_step_risk"


def test_pipeline_plan_json_warns_for_missing_artifact_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - appstore.upload_testflight:",
                "          artifact: ios_ipa",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["warnings"] == [
        {
            "code": "missing_required_artifact",
            "message": (
                "Step appstore.upload_testflight requires artifact name ios_ipa, but no previous step declares it."
            ),
            "path": "pipelines.demo.steps[0]",
        }
    ]


def test_pipeline_plan_json_warns_for_parallel_sibling_artifact_dependency(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - parallel:",
                "          steps:",
                "            - ios.flutter_build_ipa:",
                "                artifact: ios_ipa",
                "            - appstore.upload_testflight:",
                "                artifact: ios_ipa",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["warnings"] == [
        {
            "code": "parallel_artifact_dependency",
            "message": (
                "Step appstore.upload_testflight requires artifact name ios_ipa from the same parallel group; "
                "parallel branches start together."
            ),
            "path": "pipelines.demo.steps[0].parallel.steps[1]",
        }
    ]


def test_pipeline_plan_json_ignores_dynamic_or_non_string_artifact_options(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - appstore.upload_testflight:",
                "          artifact: ${values.ios_artifact}",
                "      - firebase.upload_app_distribution:",
                "          artifact:",
                "            - android_aab",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["steps"][0]["artifact_flow"]["requires_names"] == []
    assert payload["steps"][1]["artifact_flow"]["requires_names"] == []
    assert payload["warnings"] == []


def test_pipeline_plan_json_artifact_flow_grouped_requires(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - firebase.upload_app_distribution:",
                "          artifact: android_aab",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["steps"][0]["artifact_flow"]["requires"] == [
        {"types": ["android_aab", "android_apk"], "mode": "any", "names": ["android_aab"]}
    ]
    assert payload["steps"][0]["artifact_flow"]["requires_names"] == ["android_aab"]


def test_pipeline_plan_json_any_requirement_allows_one_available_name(tmp_path, monkeypatch):
    _write_any_artifact_plugin(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "plugins:",
                "  - cdt_steps.artifacts",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - demo.produce_a:",
                "          artifact_a: app_a",
                "      - demo.consume_any:",
                "          artifact_a: app_a",
                "          artifact_b: app_b",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["warnings"] == []


def test_pipeline_plan_json_any_requirement_warns_once_for_parallel_sibling_names(tmp_path, monkeypatch):
    _write_any_artifact_plugin(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "plugins:",
                "  - cdt_steps.artifacts",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - parallel:",
                "          steps:",
                "            - demo.produce_a:",
                "                artifact_a: app_a",
                "            - demo.consume_any:",
                "                artifact_a: app_a",
                "                artifact_b: app_b",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["warnings"] == [
        {
            "code": "parallel_artifact_dependency",
            "message": (
                "Step demo.consume_any requires one of artifact names: app_a, app_b, "
                "but matching artifacts are produced in the same parallel group; "
                "parallel branches start together."
            ),
            "path": "pipelines.demo.steps[0].parallel.steps[1]",
        }
    ]


def test_pipeline_plan_json_any_requirement_warns_once_for_missing_names(tmp_path, monkeypatch):
    _write_any_artifact_plugin(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "plugins:",
                "  - cdt_steps.artifacts",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - demo.consume_any:",
                "          artifact_a: app_a",
                "          artifact_b: app_b",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["warnings"] == [
        {
            "code": "missing_required_artifact",
            "message": (
                "Step demo.consume_any requires one of artifact names: app_a, app_b, "
                "but no previous step declares any of them."
            ),
            "path": "pipelines.demo.steps[0]",
        }
    ]


def test_run_executes_steps_without_dry_run(tmp_path, monkeypatch):
    package = tmp_path / "cdt_steps"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "side_effect.py").write_text(
        "\n".join(
            [
                "from pathlib import Path",
                "from cdt.sdk import step",
                "",
                "@step('demo.touch')",
                "def touch(ctx, output: str):",
                "    Path(output).write_text('executed', encoding='utf-8')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "plugins:",
                "  - cdt_steps.side_effect",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - demo.touch:",
                "          output: touched.txt",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))

    result = runner.invoke(app, ["run", "demo"])

    assert result.exit_code == 0
    assert (tmp_path / "touched.txt").read_text(encoding="utf-8") == "executed"


def test_run_dry_run_does_not_execute_steps(tmp_path, monkeypatch):
    package = tmp_path / "cdt_steps"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "side_effect.py").write_text(
        "\n".join(
            [
                "from pathlib import Path",
                "from cdt.sdk import step",
                "",
                "@step('demo.touch')",
                "def touch(ctx, output: str):",
                "    Path(output).write_text('executed', encoding='utf-8')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "plugins:",
                "  - cdt_steps.side_effect",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - demo.touch:",
                "          output: touched.txt",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))

    result = runner.invoke(app, ["run", "demo", "--dry-run"])

    assert result.exit_code == 0
    assert "Pipeline: demo" in result.output
    assert "demo.touch [custom]" in result.output
    assert not (tmp_path / "touched.txt").exists()


def test_pipeline_validate_strict_fails_on_plan_warnings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - appstore.upload_testflight:",
                "          artifact: ios_ipa",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "validate", "demo", "--strict", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 1
    assert payload["warnings"][0]["code"] == "missing_required_artifact"
    assert payload["errors"][0]["code"] == "strict_missing_required_artifact"


def test_pipeline_validate_strict_text_prints_warning_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - appstore.upload_testflight:",
                "          artifact: ios_ipa",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "validate", "demo", "--strict"])

    assert result.exit_code == 1
    assert result.output.count("requires artifact name ios_ipa") == 1


def test_pipeline_preflight_checks_selected_pipeline_tools_and_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FIREBASE_TOKEN", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: None)
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - firebase.upload_app_distribution:",
                "          artifact: android_aab",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["pipeline", "preflight", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 1
    assert payload["missing_tools"] == ["firebase"]
    assert payload["missing_env"] == ["FIREBASE_APP_ID_ANDROID", "FIREBASE_TOKEN or GOOGLE_APPLICATION_CREDENTIALS"]


def test_firebase_preflight_accepts_either_auth_source_and_environment_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: "/usr/bin/firebase")
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  demo:",
                "    steps:",
                "      - firebase.upload_app_distribution:",
                "          artifact: android_aab",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    dotenv = tmp_path / ".env"
    dotenv.write_text("FIREBASE_APP_ID_ANDROID=app-id\n", encoding="utf-8")

    cases = [
        ("FIREBASE_TOKEN=token\n", {}, True, []),
        ("GOOGLE_APPLICATION_CREDENTIALS=/dotenv/key.json\n", {}, True, []),
        ("", {"GOOGLE_APPLICATION_CREDENTIALS": "/shell/key.json"}, True, []),
        ("", {}, False, ["FIREBASE_TOKEN or GOOGLE_APPLICATION_CREDENTIALS"]),
        (
            "GOOGLE_APPLICATION_CREDENTIALS=/dotenv/key.json\n",
            {"GOOGLE_APPLICATION_CREDENTIALS": "/shell/key.json"},
            True,
            [],
        ),
    ]
    for contents, overrides, expected_ok, expected_missing in cases:
        dotenv.write_text("FIREBASE_APP_ID_ANDROID=app-id\n" + contents, encoding="utf-8")
        for key in ("FIREBASE_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)
        result = runner.invoke(app, ["pipeline", "preflight", "demo", "--json"])
        payload = json.loads(result.output)
        assert (payload["status"] == "ok") is expected_ok
        assert payload["missing_env"] == expected_missing
        assert next(check for check in payload["env"] if check["name"] == "FIREBASE_APP_ID_ANDROID")["present"]


def test_prod_user_agent_preflight_requires_pachca_env_only_for_pachca(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cdt.yaml").write_text(
        "version: 1\npipelines:\n  prod:\n    steps:\n      - notify.prod_user_agent\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("NOTIFY_PROVIDER=telegram\n", encoding="utf-8")

    telegram_result = runner.invoke(app, ["pipeline", "preflight", "prod", "--json"])
    telegram_payload = json.loads(telegram_result.output)
    (tmp_path / ".env").write_text("NOTIFY_PROVIDER=pachca\n", encoding="utf-8")
    pachca_result = runner.invoke(app, ["pipeline", "preflight", "prod", "--json"])
    pachca_payload = json.loads(pachca_result.output)

    assert telegram_result.exit_code == 0
    assert telegram_payload["missing_env"] == []
    assert pachca_result.exit_code == 1
    assert pachca_payload["missing_env"] == ["PACHCA_USER_AGENT_WEBHOOK_URL", "UA_APP_NAME"]


def _write_any_artifact_plugin(tmp_path):
    package = tmp_path / "cdt_steps"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "artifacts.py").write_text(
        "\n".join(
            [
                "from cdt.sdk import ResultProduction, ResultRequirement, step",
                "",
                "@step(",
                "    'demo.produce_a',",
                "    category='demo',",
                "    risk='artifact',",
                "    produces=[ResultProduction('demo_artifact', name_options=['artifact_a'])],",
                ")",
                "def produce_a(ctx, artifact_a: str):",
                "    pass",
                "",
                "@step(",
                "    'demo.consume_any',",
                "    category='demo',",
                "    risk='upload',",
                "    requires=[",
                "        ResultRequirement(",
                "            ('demo_artifact_a', 'demo_artifact_b'),",
                "            mode='any',",
                "            name_options=['artifact_a', 'artifact_b'],",
                "        )",
                "    ],",
                ")",
                "def consume_any(ctx, artifact_a: str, artifact_b: str):",
                "    pass",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_pipeline_plan_json_includes_inputs_declarations(tmp_path, monkeypatch):
    _write_inputs_project(tmp_path, monkeypatch)

    result = runner.invoke(app, ["pipeline", "plan", "demo", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["inputs"] == {"version": {"required": True, "pattern": r"^\d+\.\d+\.\d+$"}}
    assert "0.5.2" not in result.output


def test_pipeline_inspect_human_output_lists_inputs(tmp_path, monkeypatch):
    _write_inputs_project(tmp_path, monkeypatch)

    result = runner.invoke(app, ["pipeline", "inspect", "demo"])

    assert result.exit_code == 0
    assert "Inputs:" in result.output
    pattern = r"^\d+\.\d+\.\d+$"
    assert f"version (required, pattern: {pattern})" in result.output


def test_run_dry_run_validates_declared_inputs(tmp_path, monkeypatch):
    _write_inputs_project(tmp_path, monkeypatch)

    missing = runner.invoke(app, ["run", "demo", "--dry-run"])
    unknown = runner.invoke(app, ["run", "demo", "--dry-run", "--input", "version=0.5.2", "--input", "oops=1"])
    mismatch = runner.invoke(app, ["run", "demo", "--dry-run", "--input", "version=not-semver"])
    valid = runner.invoke(app, ["run", "demo", "--dry-run", "--input", "version=0.5.2"])

    assert missing.exit_code != 0
    assert "Missing required pipeline input" in missing.output
    assert unknown.exit_code != 0
    assert "Unknown pipeline input" in unknown.output
    assert mismatch.exit_code != 0
    assert "does not match pattern" in mismatch.output
    assert valid.exit_code == 0, valid.output
    assert "Pipeline: demo" in valid.output
    assert not (tmp_path / ".cdt" / "runs").exists()
    assert not (tmp_path / "message.txt").exists()


def test_run_passes_inputs_to_step_interpolation(tmp_path, monkeypatch):
    _write_inputs_project(tmp_path, monkeypatch)

    result = runner.invoke(app, ["run", "demo", "--input", "version=0.5.2"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "message.txt").read_text(encoding="utf-8") == "0.5.2"


def test_run_rejects_malformed_input_entries(tmp_path, monkeypatch):
    _write_inputs_project(tmp_path, monkeypatch)

    missing_equals = runner.invoke(app, ["run", "demo", "--input", "version"])
    empty_key = runner.invoke(app, ["run", "demo", "--input", "=0.5.2"])
    duplicate = runner.invoke(
        app,
        ["run", "demo", "--input", "version=0.5.2", "--input", "version=0.5.3"],
    )

    assert missing_equals.exit_code != 0
    assert "Use--inputKEY=VALUE" in _compact_visible_text(missing_equals.output)
    assert empty_key.exit_code != 0
    assert "keymustnotbeempty" in _compact_visible_text(empty_key.output)
    assert duplicate.exit_code != 0
    assert "Duplicate--inputkey:version" in _compact_visible_text(duplicate.output)


def test_pipeline_plan_reports_appstore_submit_review_step(tmp_path, monkeypatch):
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  submit:",
                "    risk: production",
                "    steps:",
                "      - appstore.submit_review:",
                "          whats_new:",
                "            ru: Исправления и улучшения",
                "          release_mode: manual",
                "          phased_release: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["pipeline", "plan", "submit", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["declared_risk"] == "production"
    assert payload["overall_risk"] == "upload"
    assert payload["errors"] == []
    assert payload["warnings"] == []
    assert payload["steps"][0]["name"] == "appstore.submit_review"
    assert payload["steps"][0]["risk"] == "upload"
    assert payload["steps"][0]["artifact_flow"] == {
        "requires": [],
        "requires_names": [],
        "produces_names": [],
        "produces_types": ["review_submission"],
    }


def test_pipeline_plan_carries_production_risk_error_for_submit_review(tmp_path, monkeypatch):
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  submit:",
                "    steps:",
                "      - sequence:",
                "          steps:",
                "            - appstore.submit_review:",
                "                whats_new:",
                "                  ru: Исправления и улучшения",
                "                release_mode: manual",
                "                phased_release: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["pipeline", "plan", "submit", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 1  # a validation error makes the plan exit non-zero
    assert payload["errors"] == [
        {
            "code": "production_risk_required",
            "message": (
                "Step appstore.submit_review submits an app for App Store review and requires pipeline risk: "
                "production (declared risk: 'standard')."
            ),
            "path": "pipelines.submit.steps[0].sequence.steps[0]",
        }
    ]


def test_pipeline_plan_reports_appstore_update_metadata_step(tmp_path, monkeypatch):
    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  meta:",
                "    risk: production",
                "    steps:",
                "      - step: appstore.update_metadata",
                "        with:",
                '          version: "1.2.3"',
                "          localizations:",
                "            ru:",
                "              whats_new: Исправления и улучшения",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["pipeline", "plan", "meta", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 0
    assert payload["declared_risk"] == "production"
    assert payload["overall_risk"] == "upload"
    assert payload["errors"] == []
    assert payload["warnings"] == []
    assert payload["steps"][0]["name"] == "appstore.update_metadata"
    assert payload["steps"][0]["risk"] == "upload"
    assert payload["steps"][0]["artifact_flow"] == {
        "requires": [],
        "requires_names": [],
        "produces_names": [],
        "produces_types": ["appstore_metadata"],
    }


def test_pipeline_plan_carries_production_risk_error_for_update_metadata(tmp_path, monkeypatch):
    """The production requirement is recursive and covers conditionally skipped leaves."""

    (tmp_path / "cdt.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "pipelines:",
                "  meta:",
                "    inputs:",
                "      update:",
                "        required: false",
                "    steps:",
                "      - parallel:",
                "          steps:",
                "            - step: appstore.update_metadata",
                "              with:",
                '                version: "1.2.3"',
                "                localizations:",
                "                  ru:",
                "                    whats_new: Исправления и улучшения",
                "              when:",
                "                input: update",
                '                equals: "yes"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["pipeline", "plan", "meta", "--json"])
    payload = json.loads(result.output)

    assert result.exit_code == 1  # a validation error makes the plan exit non-zero
    assert payload["errors"] == [
        {
            "code": "production_risk_required",
            "message": (
                "Step appstore.update_metadata updates localized App Store metadata texts and requires pipeline "
                "risk: production (declared risk: 'standard')."
            ),
            "path": "pipelines.meta.steps[0].parallel.steps[0]",
        }
    ]
