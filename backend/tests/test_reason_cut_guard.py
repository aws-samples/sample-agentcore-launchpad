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
# what an error is stored or sent as
_ERROR_NAME = re.compile(r"(?:^|_)error$|^(?:failure_reason|last_detail|upstream_message|"
                         r"message|detail)$")
_HIDES = {"kept_reason", "whole_reason", "short_reason", "cut_reason"}
# of an exception: its class and its code, not its text
_CODES = re.compile(r"type\(\w+\)\.__name__|\w+\.code\b|getattr\(\w+, ['\"]code['\"][^()]*\)|"
                    r"aws_error_code\(\w+\)")
_SAID = {"stderr", "stdout"}  # what a command said when it failed
_SHORTEST = 60  # fewer characters are a name, and fewer entries a list's

NOT_YET: dict[str, int] = {
    "dlc/engine.py:finalize_run": 1,
    "dlc/scheduler.py:run_due_watches": 2,
    "dlc/scheduler.py:tick": 1,
    "evaluation/pipeline_routers.py:_run_agentcore": 1,
    "evaluation/pipeline_routers.py:_run_pipeline": 1,
    "evaluation/recommendations.py:_harness_inputs": 2,
    "evaluation/routers.py:_unverifiable": 1,
    "evaluation/service.py:run_results": 1,
    "greenlight_steward/changes.py:settle_run": 1,
    "greenlight_steward/host/launcher.py:tool_problems": 1,
    "greenlight_steward/isolation.py:_message": 1,
    "greenlight_steward/runner.py:as_result": 1,
    "routers/governance.py:policy_test": 3,
    "routers/governance.py:start_generation": 1,
    "schemas/requirements.py:resolve_pins": 1,
    "services/aws_context.py:_error": 1,
    "services/aws_context.py:_step": 1,
    "services/aws_context.py:stream_error": 1,
    "services/gateway_tools.py:check_external": 1,
    "services/gateway_tools.py:publish_lambda": 1,
    "services/governance.py:reconcile_policy_changes": 1,
    "services/governance.py:run_policy_change": 2,
    "services/governance.py:start_generation": 1,
    "services/harness_convert.py:_last_json": 1,
    "services/model_prices.py:refresh_model_prices": 1,
    "services/model_settings.py:_short_error": 1,
    "services/observability.py:session_transcript": 1,
    "services/skill_ingest.py:install_git": 3,
    "services/sso_oidc.py:_http_json": 1,
    "services/system_update.py:_event": 1,
    "services/system_update.py:read_result": 1,
    "services/system_update.py:run_prepare": 1,
    "skill_lab/tasksets.py:_validate_files": 2,
}
# named like an error, and none
NOT_AN_ERROR = {
    "routers/sso.py:oidc_callback",  # the `error` an identity provider answers with is a code
    "evaluation/pipeline_logs.py:samples",  # a log record the caller chose to look at
    "services/marketplace.py:_requirements",  # a description
    "services/mcp_reviews.py:hint",  # a description
}


def _length(node: ast.AST | None) -> bool:
    """How much is kept: a number, a name of one, or a sum of them."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int) and node.value >= _SHORTEST
    if isinstance(node, ast.BinOp):
        return _length(node.left) or _length(node.right)
    return isinstance(node, ast.Name | ast.Attribute)


def _is_cut(node: ast.AST) -> bool:
    """``text[:300]``, ``text[0:limit]``, and the end of one: ``text[-500:]``."""
    if not (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice)):
        return False
    lower, upper = node.slice.lower, node.slice.upper
    if upper is None:
        return (isinstance(lower, ast.UnaryOp) and isinstance(lower.op, ast.USub)
                and _length(lower.operand))
    from_start = lower is None or (isinstance(lower, ast.Constant) and lower.value == 0)
    return from_start and _length(upper)


def _calls(node: ast.AST) -> set[str]:
    return {n.func.id if isinstance(n.func, ast.Name) else n.func.attr for n in ast.walk(node)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name | ast.Attribute)}


def _tells(node: ast.AST, errors: set[str]) -> bool:
    """Whether the value has the text of one of these errors in it, not masked."""
    if isinstance(node, ast.Call) and _calls(node) & _HIDES and isinstance(
            node.func, ast.Name | ast.Attribute) and ast.unparse(node.func).split(
                ".")[-1] in _HIDES:
        return False
    if isinstance(node, ast.Name):
        return node.id in errors or node.id in _SAID
    if isinstance(node, ast.Attribute | ast.Call) and _CODES.fullmatch(ast.unparse(node)):
        return False
    if isinstance(node, ast.Attribute) and node.attr in _SAID:
        return True
    return any(_tells(child, errors) for child in ast.iter_child_nodes(node))


def _own(function: ast.AST) -> list[ast.AST]:
    """The nodes of a function, without those of the functions in it."""
    nodes, todo = [], list(ast.iter_child_nodes(function))
    while todo:
        node = todo.pop()
        nodes.append(node)
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            todo += ast.iter_child_nodes(node)
    return nodes


def _named(node: ast.AST) -> list[tuple[str, ast.AST]]:
    """(name, value) of everything a node stores or sends under a name."""
    if isinstance(node, ast.Assign):
        pairs = []
        for target in node.targets:
            if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                pairs += zip(target.elts, node.value.elts, strict=False)
            else:
                pairs.append((target, node.value))
        return [(t.attr if isinstance(t, ast.Attribute) else t.id if isinstance(t, ast.Name)
                 else str(t.slice.value) if isinstance(t, ast.Subscript)
                 and isinstance(t.slice, ast.Constant) else "", value) for t, value in pairs]
    if isinstance(node, ast.AnnAssign | ast.NamedExpr) and isinstance(
            node.target, ast.Name) and node.value is not None:
        return [(node.target.id, node.value)]
    if isinstance(node, ast.Call):
        return [(k.arg, k.value) for k in node.keywords if k.arg]
    if isinstance(node, ast.Dict):
        return [(str(k.value), v) for k, v in zip(node.keys, node.values, strict=True)
                if isinstance(k, ast.Constant)]
    return []


def found_in(source: str) -> list[tuple[str, int]]:
    """``(function, line)`` of every cut of an error that was not masked first: of the text of
    an exception or of a command, also through a variable, and of anything that is stored or
    sent under an error's name. A parameter is looked at only by its type."""
    hits: dict[int, str] = {}

    def visit(function: ast.AST, name: str, outer: set[str]) -> None:
        nodes, errors = _own(function), set(outer)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            args = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
            errors -= {a.arg for a in args}
            errors |= {a.arg for a in args if a.annotation is not None and re.search(
                r"Exception|Error\b", ast.unparse(a.annotation))}
        errors |= {n.name for n in nodes if isinstance(n, ast.ExceptHandler) and n.name}
        while True:  # a variable that holds the text of one is one too
            more = {n.target.id for n in nodes if isinstance(n, ast.AugAssign)
                    and isinstance(n.target, ast.Name) and _tells(n.value, errors)}
            more |= {key for n in nodes if isinstance(n, ast.Assign | ast.AnnAssign | ast.NamedExpr)
                     for key, value in _named(n) if key.isidentifier() and _tells(value, errors)}
            if more <= errors:
                break
            errors |= more
        for node in nodes:
            # a masked text is cut at a word, by `cut_reason`
            if _is_cut(node) and (_tells(node.value, errors) or _calls(node.value) & (
                    _HIDES - {"kept_reason"})):
                hits[node.lineno] = name
            for key, value in _named(node):
                if _ERROR_NAME.search(key):
                    hits.update({cut.lineno: name for cut in ast.walk(value) if _is_cut(cut)
                                 and not _CODES.search(ast.unparse(cut.value))})
        for node in nodes:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(node, node.name, errors)

    visit(ast.parse(source), "", set())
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
    'save(str(exc)[:limit])',
    'save(str(exc)[0:500])',
    'save(str(exc)[-500:])',
    'save(str(exc)[-limit:])',
    'save(str(exc)[:MAX - 1])',
    'out = {"message": said[:300]}',
    'save(detail=(said or "")[:limit])',
    'save(f"exit {proc.returncode}: {proc.stderr[-500:]}")',
    'save(str(exc.detail)[:300])',
])
def test_the_check_finds(line):
    assert found_in(f"try:\n    go()\nexcept Exception as exc:\n    {line}\n") == [("", 4)]


@pytest.mark.parametrize("lines", [
    ["text = str(exc)", "save(text[:300])"],
    ["text = f'failed: {exc}'", "told = text.strip()", "save(told[-300:])"],
    ["text = ''", "text += str(exc)", "save(text[:limit])"],
    ["code, text = 'x', str(exc)", "save(text[:300])"],
    ["said = str(exc)", "def tell():", "    return said[:300]"],
])
def test_the_check_finds_a_cut_through_a_variable(lines):
    body = "".join(f"        {line}\n" for line in lines)
    source = f"def run():\n    try:\n        go()\n    except Exception as exc:\n{body}"
    assert [line for _, line in found_in(source)] == [4 + len(lines)]


@pytest.mark.parametrize("line", [
    'row.error = kept_reason(str(exc), 500)',
    'save(kept_reason(f"{type(exc).__name__}: {exc}", LIMIT))',
    'error = (getattr(exc, "code", None) or type(exc).__name__)[:120]',
    'rows = rows[:100]',
    'name = title[:80]',
    'save(aws_error_code(exc)[:64])',
    'save(hashlib.sha256(body).hexdigest()[:64])',
    'save(cut_reason(shown.failure(str(exc)), 200))',
    'text = kept_reason(str(exc), 500); save(text[:100])',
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
