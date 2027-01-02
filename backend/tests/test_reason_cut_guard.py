"""An error is masked before it is cut: half a credential has no shape to be known by.

``failure_reason.kept_reason`` does both, so nothing else cuts an exception's text or an error
that is stored or sent. This reads the source of ``app`` and lists every place that does;
``NOT_YET`` holds the ones from before the rule, and may only become shorter.
"""

import ast
import re
from collections import Counter
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

APP = Path(__file__).resolve().parents[1] / "app"
# the one place that cuts, and code that runs outside the platform
EXEMPT = ("core/failure_reason.py", "templates/", "assistant/lambda_runtime/")
_ERROR_NAME = re.compile(r"(?:^|_)error$|^(?:failure_reason|last_detail|upstream_message)$")
_HIDES = {"whole_reason", "short_reason"}

NOT_YET: dict[str, int] = {
    "dlc/engine.py:finalize_run": 1,
    "dlc/scheduler.py:run_due_watches": 2,
    "dlc/scheduler.py:tick": 1,
    "evaluation/pipeline_routers.py:_run_agentcore": 1,
    "evaluation/pipeline_routers.py:_run_pipeline": 1,
    "evaluation/recommendations.py:_harness_inputs": 2,
    "evaluation/routers.py:_unverifiable": 1,
    "evaluation/service.py:run_results": 1,
    "routers/governance.py:policy_test": 1,
    "routers/governance.py:start_generation": 1,
    "services/aws_context.py:_error": 1,
    "services/gateway_tools.py:check_external": 1,
    "services/gateway_tools.py:publish_lambda": 1,
    "services/governance.py:reconcile_policy_changes": 1,
    "services/governance.py:run_policy_change": 2,
    "services/governance.py:start_generation": 1,
    "services/model_prices.py:refresh_model_prices": 1,
    "services/system_update.py:read_result": 1,
    "services/system_update.py:run_prepare": 1,
}
# a code that is named like an error: the `error` parameter an identity provider answers with
NOT_AN_ERROR = {"routers/sso.py:oidc_callback"}


def _is_cut(node: ast.AST) -> bool:
    """``text[:300]``: a length, as a number or a constant; not ``[:1]`` of a list."""
    if not (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice)):
        return False
    upper = node.slice.upper
    if node.slice.lower is not None or upper is None:
        return False
    if isinstance(upper, ast.Constant):
        return isinstance(upper.value, int) and upper.value >= 60
    return isinstance(upper, ast.Name | ast.Attribute) and ast.unparse(upper).split(
        ".")[-1].isupper()


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _code_of(exc_names: set[str], cut: ast.Subscript) -> bool:
    """Only the exception's class or code is cut, not its text."""
    told = ast.unparse(cut.value)
    return not any(re.search(rf"\b{name}\b(?!\.code\b|, ['\"]code['\"]|\)\.__name__)", told)
                   for name in exc_names)


def found_in(source: str) -> list[tuple[str, int]]:
    """``(function, line)`` of every cut of an error that was not masked first."""
    tree = ast.parse(source)
    hits: dict[int, str] = {}

    def errors_of(node: ast.AST) -> list[ast.AST]:
        """The values that are stored or sent as an error by this node."""
        if isinstance(node, ast.Assign):
            names = [t.attr if isinstance(t, ast.Attribute) else t.id if isinstance(t, ast.Name)
                     else t.slice.value if isinstance(t, ast.Subscript)
                     and isinstance(t.slice, ast.Constant) else "" for t in node.targets]
            return [node.value] if any(_ERROR_NAME.search(str(n)) for n in names) else []
        if isinstance(node, ast.Call):
            return [k.value for k in node.keywords if k.arg and _ERROR_NAME.search(k.arg)]
        if isinstance(node, ast.Dict):
            return [v for k, v in zip(node.keys, node.values, strict=True)
                    if isinstance(k, ast.Constant) and _ERROR_NAME.search(str(k.value))]
        return []

    def visit(node: ast.AST, function: str, excs: frozenset[str]) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            excs |= {a.arg for a in args if a.annotation is not None and re.search(
                r"Exception|Error\b", ast.unparse(a.annotation))}
        if isinstance(node, ast.ExceptHandler) and node.name:
            excs |= {node.name}
        if _is_cut(node):
            hidden = {n.func.id for n in ast.walk(node.value)
                      if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            about = excs & _names(node.value)
            if hidden & _HIDES or (about and not _code_of(about, node)):
                hits[node.lineno] = function
        for value in errors_of(node):
            for inner in ast.walk(value):
                if _is_cut(inner) and not (excs and _names(inner.value) & excs
                                           and _code_of(excs, inner)):
                    hits[inner.lineno] = function
        for child in ast.iter_child_nodes(node):
            visit(child, function, excs)

    visit(tree, "", frozenset())
    return [(hits[line], line) for line in sorted(hits)]


def test_nothing_cuts_an_error_that_was_not_masked_first():
    found: dict[str, list[int]] = {}
    for path in sorted(APP.rglob("*.py")):
        name = path.relative_to(APP).as_posix()
        if not name.startswith(EXEMPT):
            for function, line in found_in(path.read_text()):
                found.setdefault(f"{name}:{function}", []).append(line)
    counted = Counter({place: len(lines) for place, lines in found.items()
                       if place not in NOT_AN_ERROR})
    new = {place: found[place] for place in counted - Counter(NOT_YET)}
    assert not new, f"mask before you cut (core/failure_reason.kept_reason): {new}"
    assert not Counter(NOT_YET) - counted, "fixed: take it out of NOT_YET"


@pytest.mark.parametrize("line", [
    'row.error = str(exc)[:500]',
    'row.error = f"{type(exc).__name__}: {exc}"[:LIMIT]',
    'save(row, f"cleanup: {exc}"[:500])',
    'save(row, error=" · ".join(parts)[:500])',
    'out = {"error": reason[:300]}',
    'out["tool_error"] = (err or "ended")[:300]',
    'save(mask_text(str(exc))[:500])',
    'save((whole_reason(str(exc)) or "")[:500])',  # cuts a word in two
])
def test_the_check_finds(line):
    assert found_in(f"try:\n    go()\nexcept Exception as exc:\n    {line}\n") == [("", 4)]


@pytest.mark.parametrize("line", [
    'row.error = kept_reason(str(exc), 500)',
    'save(kept_reason(f"{type(exc).__name__}: {exc}", LIMIT))',
    'error = (getattr(exc, "code", None) or type(exc).__name__)[:120]',
    'rows = rows[:100]',
    'name = title[:80]',
])
def test_the_check_leaves_alone(line):
    assert found_in(f"try:\n    go()\nexcept Exception as exc:\n    {line}\n") == []


SECRET = "sk-fakeshaped1234567890"


def _keeps() -> dict[str, tuple[int, object]]:
    """Where an error is written down: its limit, and the text that is kept of one."""
    from app.assistant import evaluation_assets
    from app.assistant import service as assistant
    from app.evaluation import agentcore_eval
    from app.evaluation import service as evaluation
    from app.optimization.providers.base import OptimizeResult
    from app.services import storage_provision
    from app.services.invoke import upstream_invoke_error

    def aws(text):
        return ClientError({"Error": {"Code": "ThrottlingException", "Message": text}}, "Invoke")

    return {
        "scenario": (300, lambda text: evaluation._scenario_error(aws(text))["error"]),
        "session": (300, lambda text: agentcore_eval.summarize_session_failures(
            {}, [{"session.id": "s", "error.message": text}], ["s"])["sessions"][0]["message"]),
        "assets": (400, lambda text: evaluation_assets._safe_error(aws(text))),
        "assistant": (200, lambda text: assistant._short(RuntimeError(text))),
        "provider": (300, lambda text: OptimizeResult.failed(text).error),
        "storage": (500, lambda text: storage_provision._failure_text(aws(text))),
        "upstream": (500, lambda text: upstream_invoke_error(aws(text)).detail["upstream_message"]),
    }


@pytest.mark.parametrize("place", ["scenario", "session", "assets", "assistant", "provider",
                                   "storage", "upstream"])
def test_a_written_error_holds_no_part_of_a_credential(place):
    limit, keep = _keeps()[place]
    for before in range(limit - 120, limit + 5):
        kept = keep(f"{'x' * (before % 7)} {'y ' * (before // 2)}{SECRET} and on {'z ' * 300}")
        assert "sk-" not in kept and len(kept) <= limit + 30, kept[-60:]
