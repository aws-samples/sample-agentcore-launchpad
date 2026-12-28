"""Agents built on the retired Strands Studio canvas (method ``studio``).

No canvas regenerates their code any more, so what they run is ``spec.code`` as stored.
This module answers what a re-publish of that code needs:

* **which models it calls** (`models`) — read from the code itself, because the execution
  role must grant exactly those. The flow is only consulted when the code shows no model
  use: a node that names no model was generated with whatever the canvas default was at
  the time, which only the code still records;
* **whether it may be re-published** (`require_publishable`) — not without code, and not
  while the code picks a model in a way that cannot be read, since that deploy would
  succeed and then be refused at the first call. The caller then names the models
  (``AgentSpec.allowed_models``);
* **where its provider keys are** (`drop_replaced_node_keys`, `hide_keys`) — the canvas
  stored a key in ``env`` and again on the node.
"""

import ast
import copy
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.core.config import get_settings
from app.core.errors import AppError
from app.schemas.agent import AgentSpec, byoc_model_target

METHOD = "studio"
BEDROCK_PROVIDER = "AWS Bedrock"
MANTLE_PROVIDER = "Amazon Bedrock (Mantle)"
# provider of a flow node -> the environment variable its generated code reads the key from
PROVIDER_KEYS = {"OpenAI": "OPENAI_API_KEY", MANTLE_PROVIDER: "BEDROCK_API_KEY"}
MODEL_NODE_TYPES = frozenset({"agent", "orchestrator-agent", "swarm"})
HIDDEN = "******"

# Strands model classes other than BedrockModel. Their ids belong to the provider, so they
# need no Bedrock grant — except OpenAI's Responses client pointed at Bedrock Mantle.
_OTHER_MODELS = frozenset({
    "OpenAIModel", "OpenAIResponsesModel", "AnthropicModel", "GeminiModel", "LiteLLMModel",
    "LlamaAPIModel", "LlamaCppModel", "MistralModel", "OllamaModel", "SageMakerAIModel",
    "WriterModel",
})
# bedrock-runtime operations custom tool code may call itself, by their boto3 names
_RUNTIME_CALLS = frozenset({
    "converse", "converse_stream", "invoke_model", "invoke_model_with_response_stream",
})


@dataclass(frozen=True)
class StudioModels:
    """What a studio agent calls: ``bedrock`` ids to grant one by one, ``mantle`` (its own
    IAM service), and ``unresolved`` — each place whose model could not be read."""

    bedrock: tuple[str, ...] = ()
    mantle: bool = False
    unresolved: tuple[str, ...] = ()


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _is_exact(model_id: str) -> bool:
    """A literal id the role can be scoped to: no wildcard, no display name."""
    try:
        kind, target = byoc_model_target(model_id)
    except ValueError:
        return False
    return model_id.startswith("arn:") or kind == "inference-profile" or "." in target


class _Reader:
    """One pass over the stored module. Follows a name to its assignments, and
    ``os.environ.get("X", "default")`` through the agent's own ``env``; anything less
    direct is reported rather than guessed."""

    def __init__(self, tree: ast.Module, env: Mapping[str, str]) -> None:
        self.env = env
        self.bedrock: dict[str, None] = {}
        self.unresolved: dict[str, None] = {}
        self.mantle = False
        self.seen = False
        self.assigned: dict[str, list[ast.expr]] = {}
        self.kinds = {"BedrockModel": "bedrock", **dict.fromkeys(_OTHER_MODELS, "other")}
        self.varies: set[str] = set()  # names also bound where no value can be read
        nodes = list(ast.walk(tree))
        for node in nodes:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.assigned.setdefault(target.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self.assigned.setdefault(_name(node.target), []).append(node.value)
            elif isinstance(node, ast.arg):
                self.varies.add(node.arg)
            elif isinstance(node, ast.For | ast.AsyncFor | ast.AugAssign | ast.NamedExpr):
                self.varies.add(_name(node.target))
            elif isinstance(node, ast.ImportFrom | ast.Import):
                for alias in node.names:
                    if alias.asname and alias.name in self.kinds:
                        self.kinds[alias.asname] = self.kinds[alias.name]
            elif isinstance(node, ast.ClassDef):
                # the generated Mantle adapter subclasses OpenAIResponsesModel
                for base in node.bases:
                    if _name(base) in self.kinds:
                        self.kinds[node.name] = self.kinds[_name(base)]
        for node in nodes:
            if isinstance(node, ast.Call):
                self._call(node)

    def _miss(self, node: ast.AST, why: str) -> None:
        self.unresolved[f"line {getattr(node, 'lineno', 0)}: {why}"] = None

    def _grant(self, node: ast.AST, model_id: str) -> None:
        if _is_exact(model_id):
            self.bedrock[model_id] = None
        else:
            self._miss(node, f"{model_id[:120]!r} is not a Bedrock model id")

    def _text(self, node: ast.expr | None, depth: int = 0) -> list[str] | None:
        """Every string ``node`` can be, or None when that cannot be read."""
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) else None
        if depth > 5:
            return None
        if isinstance(node, ast.Name):
            values = self.assigned.get(node.id)
            if not values or node.id in self.varies:
                return None
            found = [self._text(value, depth + 1) for value in values]
            return None if any(f is None for f in found) else [t for f in found for t in f or []]
        if isinstance(node, ast.IfExp):
            both = [self._text(node.body, depth + 1), self._text(node.orelse, depth + 1)]
            return None if None in both else [t for b in both for t in b or []]
        if isinstance(node, ast.Call):
            owner = node.func.value if isinstance(node.func, ast.Attribute) else None
            called = _name(node.func)
            if called == "getenv" or (called == "get" and _name(owner) == "environ"):
                key = self._text(node.args[0], depth + 1) if node.args else None
                # LAUNCHPAD_* and the like are set by the platform, not by this spec
                if not key or key[0].startswith(("LAUNCHPAD_", "AWS_")):
                    return None
                if value := self.env.get(key[0]):
                    return [value]
                return self._text(node.args[1], depth + 1) if len(node.args) > 1 else None
        return None

    def _call(self, node: ast.Call) -> None:
        name = _name(node.func)
        given = {k.arg: k.value for k in node.keywords if k.arg}
        if kind := self.kinds.get(name):
            self.seen = True
            if kind == "bedrock":
                texts = self._text(given.get("model_id"))
                if texts is None:
                    self._miss(node, f"{name} does not name its model_id literally")
                for text in texts or []:
                    self._grant(node, text)
                return
            markers = ast.dump(node)
            if "bedrock_mantle_config" in given or "bedrock-mantle" in markers or (
                "BEDROCK_API_KEY" in markers
            ):
                self.mantle = True
            for text in self._text(given.get("model_id")) or []:
                if text.startswith("bedrock/"):  # LiteLLM's own route to Bedrock
                    self._grant(node, text.rsplit("/", 1)[-1])
        elif name == "Agent":
            self.seen = True
            model = given.get("model", node.args[0] if node.args else None)
            if model is None or (isinstance(model, ast.Constant) and model.value is None):
                self._miss(node, "an Agent names no model, so the SDK's default is used")
            else:
                self._agent_model(node, model)
        elif name in _RUNTIME_CALLS and "modelId" in given:
            self.seen = True
            texts = self._text(given["modelId"])
            if texts is None:
                self._miss(node, f"{name}() does not name its modelId literally")
            for text in texts or []:
                self._grant(node, text)

    def _agent_model(self, node: ast.Call, model: ast.expr) -> None:
        """An Agent's ``model``: a model object (read where it is made) or an id string."""
        values = self.assigned.get(model.id, []) if isinstance(model, ast.Name) else [model]
        for value in values or [model]:
            if isinstance(value, ast.Call) and _name(value.func) in self.kinds:
                continue
            texts = self._text(value)
            if texts is None:
                self._miss(node, "an Agent's model could not be read")
            for text in texts or []:
                self._grant(node, text)


def _flow_nodes(flow: Any) -> list[dict[str, Any]]:
    nodes = flow.get("nodes") if isinstance(flow, dict) else None
    return [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []


def _data(node: dict[str, Any]) -> dict[str, Any]:
    return node["data"] if isinstance(node.get("data"), dict) else {}


def models(spec: AgentSpec) -> StudioModels:
    """The models ``spec`` calls. ``allowed_models`` settles what could not be read: the
    caller named them, so nothing is left unresolved."""
    reader = None
    unresolved: dict[str, None] = {}
    if spec.code:
        try:
            reader = _Reader(ast.parse(spec.code), spec.env)
        except (SyntaxError, ValueError, RecursionError):
            unresolved["the stored code is not valid Python"] = None
    bedrock = dict(reader.bedrock) if reader else {}
    mantle = reader.mantle if reader else False
    if reader:
        unresolved.update(reader.unresolved)
    if reader is None or not reader.seen:
        # no model use visible in the code: what the nodes name is all there is to go by
        for node in _flow_nodes(spec.studio_flow):
            if node.get("type") not in MODEL_NODE_TYPES:
                continue
            data = _data(node)
            provider = data.get("modelProvider") or BEDROCK_PROVIDER
            mantle = mantle or provider == MANTLE_PROVIDER
            if provider != BEDROCK_PROVIDER:
                continue
            model_id = str(data.get("modelId") or "")
            if model_id and _is_exact(model_id):
                bedrock[model_id] = None
            else:
                label = data.get("label") or node.get("id") or "a node"
                unresolved[f"flow node {str(label)[:80]!r} names no model"] = None
        if not bedrock and not unresolved and "bedrock" in (spec.code or "").lower():
            unresolved["the code uses Bedrock, but no model id was found in it"] = None
    if spec.allowed_models:
        bedrock.update(dict.fromkeys(spec.allowed_models))
        unresolved = {}
    return StudioModels(tuple(bedrock), mantle, tuple(unresolved))


def require_code(spec: AgentSpec) -> None:
    """Refuse a studio spec without code: the zip pipeline would render its template."""
    if spec.method == METHOD and not (spec.code or "").strip():
        raise AppError(
            "agent.studio_no_code",
            "this Studio agent has no stored code, so there is nothing to publish — a "
            "deploy would replace it with the platform's generic template",
            status_code=422,
        )


def require_publishable(spec: AgentSpec) -> None:
    """Refuse, before anything is stored or built, a publish that would replace the agent
    or leave its role without a model it calls. A no-op for every other method."""
    require_code(spec)
    # the shared execution role is not scoped per agent, so there is nothing to get wrong
    if spec.method != METHOD or not get_settings().per_agent_execution_roles:
        return
    found = models(spec)
    if found.unresolved:
        raise AppError(
            "agent.studio_models_unresolved",
            "the models this agent calls could not all be read from its stored code: "
            + "; ".join(found.unresolved[:5])
            + " — name them in allowed_models, or calls would be refused after the deploy",
            {"unresolved": list(found.unresolved), "models": list(found.bedrock)},
            status_code=422,
        )


def added_models(live: AgentSpec, candidate: AgentSpec) -> list[str]:
    """What ``candidate`` calls that ``live``'s role does not grant: ids, "Bedrock Mantle",
    or a place that could not be read. A canary candidate runs under production's role."""
    before, after = models(live), models(candidate)
    return [
        *(m for m in after.bedrock if m not in before.bedrock),
        *(["Bedrock Mantle"] if after.mantle and not before.mantle else []),
        *(u for u in after.unresolved if not before.unresolved),
    ]


def publish_view(spec: dict[str, Any]) -> dict[str, Any]:
    """What the console shows before a redeploy (``GET /api/agents/{id}``, studio only)."""
    try:
        parsed = AgentSpec.model_validate(spec)
    except ValueError:  # the redeploy itself says what is wrong with it
        return {"has_code": bool((spec.get("code") or "").strip()), "models": [],
                "mantle": False, "unresolved": []}
    found = models(parsed)
    per_agent = get_settings().per_agent_execution_roles
    return {
        "has_code": bool((parsed.code or "").strip()),
        "models": list(found.bedrock),
        "mantle": found.mantle,
        "unresolved": list(found.unresolved) if per_agent else [],
    }


# ── provider keys ────────────────────────────────────────────────────────────


def _without_node_keys(flow: Any, names: Iterable[str]) -> Any:
    """``flow`` with the ``apiKey`` of the nodes whose key is one of ``names`` emptied."""
    names = set(names)
    if not any(
        _data(n).get("apiKey") and PROVIDER_KEYS.get(_data(n).get("modelProvider")) in names
        for n in _flow_nodes(flow)
    ):
        return flow
    flow = copy.deepcopy(flow)
    for node in _flow_nodes(flow):
        data = _data(node)
        if data.get("apiKey") and PROVIDER_KEYS.get(data.get("modelProvider")) in names:
            data["apiKey"] = ""
    return flow


def drop_replaced_node_keys(spec: AgentSpec, stored: dict[str, Any]) -> AgentSpec:
    """The spec without the flow's copy of a key whose ``env`` value changes. The code reads
    ``env`` only, so the copy does nothing but keep the replaced key readable."""
    if spec.method != METHOD:
        return spec
    before = stored.get("env") or {}
    changed = [n for n in PROVIDER_KEYS.values() if spec.env.get(n) != before.get(n)]
    flow = _without_node_keys(spec.studio_flow, changed)
    return spec if flow is spec.studio_flow else spec.model_copy(update={"studio_flow": flow})


def _hide_env(env: Any) -> Any:
    names = set(PROVIDER_KEYS.values())
    if not isinstance(env, dict):
        return env
    return {k: HIDDEN if k in names and v else v for k, v in env.items()}


def hide_keys(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    """A studio agent's spec as a history or an export shows it, provider keys hidden: a
    snapshot or a bundle outlives the key it was published with. Any other spec as it is."""
    if not isinstance(spec, dict) or spec.get("method") != METHOD:
        return spec
    out = {**spec, **({"env": _hide_env(spec["env"])} if "env" in spec else {})}
    if _flow_nodes(spec.get("studio_flow")):
        flow = copy.deepcopy(spec["studio_flow"])
        for node in _flow_nodes(flow):
            if _data(node).get("apiKey"):
                _data(node)["apiKey"] = HIDDEN
        out["studio_flow"] = flow
    return out


def hide_keys_deep(value: Any) -> Any:
    """`hide_keys` on every studio spec inside a document (canary artifacts, an export)."""
    if isinstance(value, dict):
        return {k: hide_keys_deep(v) for k, v in (hide_keys(value) or {}).items()}
    return [hide_keys_deep(v) for v in value] if isinstance(value, list) else value


def hide_changes(changes: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
    """`snapshots.diff_specs` rows of a studio agent with the keys hidden. Compared first,
    so a replaced key still shows as a change."""
    if spec.get("method") != METHOD:
        return changes

    def shown(field: str, value: Any) -> Any:
        top, _, key = field.partition(".")
        if top == "env":
            return _hide_env({key: value})[key] if key else _hide_env(value)
        if top == "studio_flow":
            return (hide_keys({"method": METHOD, "studio_flow": value}) or {})["studio_flow"]
        return value

    return [
        {**row, **{side: shown(row["field"], row[side]) for side in ("before", "after")}}
        for row in changes
    ]
