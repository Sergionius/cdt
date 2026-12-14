import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _commands(workflow, job):
    steps = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"][job]["steps"]
    return [line.strip() for step in steps for line in step.get("run", "").splitlines()]


def test_ci_build_removes_dist_before_build():
    commands = _commands("ci.yml", "package")
    assert commands.index("rm -rf dist") < commands.index("python -m build")


def test_all_workflow_pytest_commands_are_quiet():
    for workflow in WORKFLOWS.glob("*.yml"):
        for line in workflow.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if "pytest" in stripped and stripped.startswith("run:"):
                assert " -q" in stripped or stripped.endswith("pytest -q"), workflow


def test_ci_typecheck_targets_full_package():
    assert "python -m mypy cdt" in _commands("ci.yml", "test")


def test_ci_cli_smoke_covers_agent_release_help():
    commands = _commands("ci.yml", "test")
    for command in (
        "python -m cdt agent-release --help",
        "python -m cdt agent-release start --help",
        "python -m cdt agent-release status --help",
        "python -m cdt agent-release stop --help",
    ):
        assert command in commands


def test_release_uses_trusted_publishing_and_checksums():
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")

    assert "id-token: write" in text
    assert "pypa/gh-action-pypi-publish@release/v1" in text
    assert "sha256sum *.whl *.tar.gz > SHA256SUMS" in text
    assert "dist/SHA256SUMS" in text


def test_release_github_tag_smoke_retries_with_sleep():
    commands = _commands("release.yml", "tag-smoke")
    text = "\n".join(commands)
    assert "for attempt in 1 2 3; do" in commands
    assert 'if [ "$attempt" = "3" ]; then' in commands
    assert any(re.fullmatch(r"sleep\s+[1-9]\d*", line) for line in commands)
    assert "pip install 'git+https://github.com/Sergionius/cdt.git@${{ github.ref_name }}'" in text
