"""Architecture boundary checks for the modular pipeline core.

Small AST-based import analysis over ``cdt`` sources using only the standard
library. Each rule pins one specific boundary established by the modular-core
split; the rules deliberately do not form a general architecture analyzer.

Relative imports are resolved to absolute ``cdt`` module names, and imports
declared inside ``if TYPE_CHECKING:`` blocks are tracked separately from
runtime imports so that type-only dependencies stay distinguishable.
"""

import ast
import textwrap
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Runtime pipeline machinery and user-facing entry points. Static description
# modules must not depend on any of these, not even for typing.
RUNTIME_OR_CLI_MODULES = (
    "cdt.pipeline.config",
    "cdt.pipeline.configured",
    "cdt.pipeline.context",
    "cdt.pipeline.executor",
    "cdt.pipeline.planning",
    "cdt.pipeline.lifecycle",
    "cdt.pipeline.runner",
    "cdt.pipeline.preparation",
    "cdt.pipeline.resume",
    "cdt.capture_run",
    "cdt.runs",
    "cdt.run_output",
    "cdt.cli",
    "cdt.cli_commands",
)

# Orchestration modules that the context helper modules (status/rollback/
# timing) must stay independent of.
ORCHESTRATOR_MODULES = (
    "cdt.pipeline.runner",
    "cdt.pipeline.executor",
    "cdt.pipeline.planning",
    "cdt.pipeline.preparation",
    "cdt.pipeline.resume",
    "cdt.pipeline.lifecycle",
    "cdt.capture_run",
    "cdt.cli",
    "cdt.cli_commands",
)


def _is_type_checking_test(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    return False


def _resolve_imports(tree: ast.Module, package: str) -> tuple[set[str], set[str]]:
    """Return (runtime_modules, type_only_modules) imported by a parsed module.

    ``from x import y`` records both the ``x`` base and the ``x.y`` form so
    submodule imports cannot slip through a boundary check. Imports under an
    ``if TYPE_CHECKING:`` guard (``TYPE_CHECKING`` or ``typing.TYPE_CHECKING``)
    are reported as type-only dependencies.
    """
    runtime: set[str] = set()
    type_only: set[str] = set()

    def visit(node: ast.AST, in_type_checking: bool) -> None:
        for child in ast.iter_child_nodes(node):
            child_in_type_checking = in_type_checking
            if isinstance(child, ast.If) and _is_type_checking_test(child.test):
                child_in_type_checking = True
                visit(child, child_in_type_checking)
                continue
            if isinstance(child, ast.Import):
                names = {alias.name for alias in child.names}
            elif isinstance(child, ast.ImportFrom):
                if child.level:
                    parts = package.split(".")
                    anchor_parts = parts[: len(parts) - (child.level - 1)]
                    anchor = ".".join(anchor_parts)
                else:
                    anchor = ""
                target = f"{anchor}.{child.module}" if anchor and child.module else (child.module or anchor)
                names = {target} if target else set()
                for alias in child.names:
                    if alias.name != "*" and target:
                        names.add(f"{target}.{alias.name}")
            else:
                visit(child, child_in_type_checking)
                continue
            bucket = type_only if child_in_type_checking else runtime
            bucket.update(name for name in names if name)
            visit(child, child_in_type_checking)

    visit(tree, False)
    return runtime, type_only


def _imports_of(module_name: str) -> tuple[set[str], set[str]]:
    path = PROJECT_ROOT.joinpath(*module_name.split(".")).with_suffix(".py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return _resolve_imports(tree, package=module_name.rpartition(".")[0])


def _violations(imports: set[str], boundaries: tuple[str, ...]) -> list[str]:
    return sorted(
        name for name in imports if any(name == boundary or name.startswith(boundary + ".") for boundary in boundaries)
    )


def test_classifier_distinguishes_runtime_from_type_only_dependencies():
    source = textwrap.dedent(
        """
        import typing
        from typing import TYPE_CHECKING

        from .runs import ensure_run
        from ..redaction import SecretRedactor

        if TYPE_CHECKING:
            from .context import PipelineContext

        if typing.TYPE_CHECKING:
            from .executor import PipelineExecutor
        """
    )

    runtime, type_only = _resolve_imports(ast.parse(source), package="cdt.pipeline")

    assert runtime == {
        "typing",
        "typing.TYPE_CHECKING",
        "cdt.pipeline.runs",
        "cdt.pipeline.runs.ensure_run",
        "cdt.redaction",
        "cdt.redaction.SecretRedactor",
    }
    assert type_only == {
        "cdt.pipeline.context",
        "cdt.pipeline.context.PipelineContext",
        "cdt.pipeline.executor",
        "cdt.pipeline.executor.PipelineExecutor",
    }


@pytest.mark.parametrize(
    "module_name",
    [
        "cdt.pipeline.policy",
        "cdt.pipeline.specs",
        "cdt.pipeline.conditions",
    ],
)
def test_static_modules_do_not_import_runtime_or_cli(module_name):
    runtime, type_only = _imports_of(module_name)

    assert _violations(runtime, RUNTIME_OR_CLI_MODULES) == []
    assert _violations(type_only, RUNTIME_OR_CLI_MODULES) == []


@pytest.mark.parametrize(
    "module_name",
    [
        "cdt.pipeline.status",
        "cdt.pipeline.rollback",
        "cdt.pipeline.timing",
    ],
)
def test_context_helpers_do_not_import_orchestrator(module_name):
    runtime, type_only = _imports_of(module_name)

    assert _violations(runtime, ORCHESTRATOR_MODULES) == []
    assert _violations(type_only, ORCHESTRATOR_MODULES) == []
    # The live context is a type-only dependency: helper modules receive the
    # data or the context instance, they never import it at runtime.
    assert "cdt.pipeline.context" not in runtime


def test_executor_does_not_import_config():
    runtime, type_only = _imports_of("cdt.pipeline.executor")

    assert "cdt.pipeline.config" not in runtime
    assert "cdt.pipeline.config" not in type_only


def test_capture_orchestrator_does_not_import_cli_or_pipeline():
    runtime, type_only = _imports_of("cdt.capture_run")

    boundaries = ("cdt.cli", "cdt.cli_commands", "cdt.pipeline")
    assert _violations(runtime, boundaries) == []
    assert _violations(type_only, boundaries) == []


def test_run_output_module_does_not_import_pipeline_cli_or_runs():
    runtime, type_only = _imports_of("cdt.run_output")

    boundaries = ("cdt.pipeline", "cdt.cli", "cdt.cli_commands", "cdt.runs")
    assert _violations(runtime, boundaries) == []
    assert _violations(type_only, boundaries) == []


def test_run_lifecycle_does_not_import_pipeline_runner():
    runtime, type_only = _imports_of("cdt.pipeline.lifecycle")

    assert "cdt.pipeline.runner" not in runtime
    assert "cdt.pipeline.runner" not in type_only
