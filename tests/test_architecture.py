"""Architecture boundary checks for the modular pipeline core.

Small AST-based import analysis over ``cdt`` sources using only the standard
library. Each rule pins one specific boundary established by the modular-core
split; the rules deliberately do not form a general architecture analyzer.

Relative imports are resolved to absolute ``cdt`` module names, and imports
declared inside ``if TYPE_CHECKING:`` blocks are tracked separately from
runtime imports so that type-only dependencies stay distinguishable.

A final narrow rule scans the ``tests/`` tree itself for direct reads of the
real calendar clock (``datetime.now``, ``datetime.utcnow``, ``date.today``),
resolving import aliases through a small scope stack so fake clocks are not
flagged.
"""

import ast
import textwrap
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = PROJECT_ROOT / "tests"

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


# ---------------------------------------------------------------------------
# Time hygiene over the test tree.
#
# A deliberately narrow AST rule: flag ``datetime.now``, ``datetime.utcnow``
# and ``date.today`` calls that resolve to the real ``datetime`` module
# classes, including ordinary import aliases. The walker visits every call in
# the file, not only the ones inside ``assert`` statements — real dates can
# otherwise slip into a check through a variable or a helper. Everything else
# stays allowed: arbitrary functions named ``now``, fake-clock classes and
# their methods, method definitions, comments, strings, locally rebound names,
# and the real monotonic timers of the process integration tests.
# ---------------------------------------------------------------------------


def _bind_target_names(target: ast.AST, scope: dict[str, str]) -> None:
    """Record every simple name bound by an assignment/loop/with target."""
    if isinstance(target, ast.Name):
        scope[target.id] = "fake"
    elif isinstance(target, ast.Starred):
        _bind_target_names(target.value, scope)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            _bind_target_names(element, scope)


def _bind_pattern_names(pattern: ast.AST, scope: dict[str, str]) -> None:
    """Record every name captured by a ``match`` statement pattern."""
    for node in ast.walk(pattern):
        for attribute in ("name", "rest"):
            captured = getattr(node, attribute, None)
            if isinstance(captured, str):
                scope[captured] = "fake"


class _CalendarClockCallFinder(ast.NodeVisitor):
    """Collect direct real-calendar-clock calls, resolving import aliases.

    A small scope stack keeps the rule honest about shadowing: any rebinding
    of an imported clock name (for example a fake clock assigned to
    ``datetime`` inside a test) hides the module-level import from that point
    on, so the call is not flagged.
    """

    def __init__(self) -> None:
        self.scopes: list[dict[str, str]] = [{}]
        self.calls: list[tuple[int, str]] = []

    def _bind(self, name: str, kind: str) -> None:
        self.scopes[-1][name] = kind

    def _resolve(self, name: str) -> str | None:
        for scope in reversed(self.scopes):
            kind = scope.get(name)
            if kind and kind != "outer":
                return kind
        return None

    def _bind_params(self, arguments: ast.arguments) -> None:
        params = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
        for param in params:
            if param is not None:
                self._bind(param.arg, "fake")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            kind = "module" if alias.name == "datetime" else "fake"
            self._bind(alias.asname or alias.name.split(".")[0], kind)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == "*":
                continue
            kind = "fake"
            if node.module == "datetime" and not node.level and alias.name in {"datetime", "date"}:
                kind = alias.name
            self._bind(alias.asname or alias.name, kind)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        # A definition named ``now``/``today`` is not a call to the real clock.
        self._bind(node.name, "fake")
        self.scopes.append({})
        self._bind_params(node.args)
        self.generic_visit(node)
        self.scopes.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.scopes.append({})
        self._bind_params(node.args)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind(node.name, "fake")
        self.scopes.append({})
        self.generic_visit(node)
        self.scopes.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self.scopes.append({})
        for generator in node.generators:
            _bind_target_names(generator.target, self.scopes[-1])
        self.generic_visit(node)
        self.scopes.pop()

    visit_SetComp = visit_ListComp
    visit_DictComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            _bind_target_names(target, self.scopes[-1])
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            _bind_target_names(node.target, self.scopes[-1])
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        _bind_target_names(node.target, self.scopes[-1])
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        _bind_target_names(node.target, self.scopes[-1])
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                _bind_target_names(item.optional_vars, self.scopes[-1])
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        _bind_target_names(node.target, self.scopes[-1])
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self._bind(node.name, "fake")
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        for name in node.names:
            self._bind(name, "outer")

    visit_Nonlocal = visit_Global

    def visit_Match(self, node: ast.Match) -> None:
        for case in node.cases:
            _bind_pattern_names(case.pattern, self.scopes[-1])
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        self._check_call(node)
        self.generic_visit(node)

    def _check_call(self, node: ast.Call) -> None:
        func = node.func
        if not isinstance(func, ast.Attribute):
            return  # a bare ``now()`` call is an arbitrary helper, not the classmethod
        parts: list[str] = []
        base: ast.AST = func
        while isinstance(base, ast.Attribute):
            parts.append(base.attr)
            base = base.value
        if not isinstance(base, ast.Name):
            return  # calls on expressions (``Clock().now()``) are not the real clock
        kind = self._resolve(base.id)
        if kind == "module":
            dotted = ".".join(reversed(parts))
            if dotted in {"datetime.now", "datetime.utcnow", "date.today"}:
                self.calls.append((node.lineno, dotted))
        elif kind == "datetime" and parts in (["now"], ["utcnow"]):
            self.calls.append((node.lineno, f"datetime.{parts[0]}"))
        elif kind == "date" and parts == ["today"]:
            self.calls.append((node.lineno, "date.today"))


def _calendar_clock_calls(path: Path) -> list[tuple[int, str]]:
    """Return sorted ``(line, call)`` pairs of direct real-clock calls.

    Only ``datetime.now``, ``datetime.utcnow`` and ``date.today`` resolved to
    the real ``datetime`` classes are reported, including import aliases;
    fake clocks, definitions, strings and comments are ignored.
    """
    finder = _CalendarClockCallFinder()
    finder.visit(ast.parse(path.read_text(encoding="utf-8")))
    return sorted(finder.calls)


def _calendar_clock_offenders(tests_dir: Path) -> list[str]:
    """Return ``path:line: call()`` diagnostics across the whole tests tree.

    The rule always covers the current tree: there is no Git-diff baseline
    and no promise of "only new violations".
    """
    root = tests_dir.parent
    return [
        f"{path.relative_to(root).as_posix()}:{line}: {call}()"
        for path in sorted(tests_dir.rglob("*.py"))
        for line, call in _calendar_clock_calls(path)
    ]


def test_tests_do_not_read_the_real_calendar_clock():
    offenders = _calendar_clock_offenders(TESTS_DIR)

    assert not offenders, (
        "direct calls to the real calendar clock in tests/ "
        "(pass a fixed moment or patch the consumer module, see tests/conftest.py):\n"
        + "\n".join(offenders)
    )


def test_calendar_clock_rule_ignores_fake_clocks_and_unrelated_names(tmp_path):
    source = textwrap.dedent(
        """
        import time
        from datetime import datetime

        FIXED_MOMENT = datetime(2026, 10, 22)  # constructor call is deterministic

        class FrozenDatetime(datetime):  # fake clock: own name, own method
            @classmethod
            def now(cls, tz=None):
                return FIXED_MOMENT

        def now():  # arbitrary helper that merely shares the name
            return FIXED_MOMENT

        class Clock:
            def today(self):
                return FIXED_MOMENT

        def example():
            print(datetime.strptime("2026-10-22", "%Y-%m-%d"))  # other classmethod
            datetime = FrozenDatetime  # a rebinding shadows the real import
            print(datetime.now())  # fake clock
            print(now())  # bare helper call
            print(Clock().today())  # fake method on an expression
            print(time.monotonic())  # integration timer
            source = "datetime.utcnow()"  # a string is not a call
            # datetime.date.today() inside a comment is not a call either
        """
    )

    target = tmp_path / "test_fake_clocks.py"
    target.write_text(source, encoding="utf-8")

    assert _calendar_clock_calls(target) == []


def test_calendar_clock_rule_flags_module_import_aliases(tmp_path):
    source = textwrap.dedent(
        """
        import datetime
        import datetime as dtm

        def example():
            datetime.datetime.now()
            datetime.datetime.utcnow()
            datetime.date.today()
            dtm.datetime.now()
            dtm.date.today()
        """
    )

    target = tmp_path / "test_alias_module_clocks.py"
    target.write_text(source, encoding="utf-8")

    assert _calendar_clock_calls(target) == [
        (6, "datetime.now"),
        (7, "datetime.utcnow"),
        (8, "date.today"),
        (9, "datetime.now"),
        (10, "date.today"),
    ]


def test_calendar_clock_rule_flags_class_import_aliases(tmp_path):
    source = textwrap.dedent(
        """
        from datetime import date
        from datetime import date as d
        from datetime import datetime
        from datetime import datetime as dt

        def example():
            datetime.now()
            datetime.utcnow()
            dt.now()
            dt.utcnow()
            date.today()
            d.today()
        """
    )

    target = tmp_path / "test_alias_class_clocks.py"
    target.write_text(source, encoding="utf-8")

    assert _calendar_clock_calls(target) == [
        (8, "datetime.now"),
        (9, "datetime.utcnow"),
        (10, "datetime.now"),
        (11, "datetime.utcnow"),
        (12, "date.today"),
        (13, "date.today"),
    ]


def test_calendar_clock_diagnostics_contain_path_and_line(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    target = tests_dir / "test_calendar_clocks.py"
    target.write_text(
        textwrap.dedent(
            """
            from datetime import datetime

            def example():
                datetime.now()
            """
        ),
        encoding="utf-8",
    )

    assert _calendar_clock_offenders(tests_dir) == ["tests/test_calendar_clocks.py:5: datetime.now()"]
