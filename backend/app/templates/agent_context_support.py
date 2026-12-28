"""An agent's Agent Context (AWS Context; GLOSSARY.md) — the pure helpers every
creation method shares.

Gateway bindings sign for a scoped MCP Gateway with the agent role. Its
dedicated target signs the downstream request as context-mcp (ADR 0004).
An agent bound directly to an Agent Context reaches AWS Context's MCP server
(``https://context-mcp.<region>.api.aws/mcp``, SigV4 signing name ``context-mcp``)
with its **own execution role** (ADR 0003), the way AWS's guide wires each framework
(docs.aws.amazon.com/context/latest/userguide/sdks-and-frameworks.html):

* **Harness** (方式B) — a ``remote_mcp`` tool with ``outboundAuth.awsIam`` signing
  as ``context-mcp``: no proxy, the Harness signs with its execution role
  (`deployer/harness.py`);
* **Strands** (``zip_runtime``) — ``strands.tools.mcp.MCPClient`` over
  ``mcp_proxy_for_aws.client.aws_iam_streamablehttp_client`` in process
  (`agent_context_tools.py.tmpl`);
* **Claude Agent SDK** (``container``, 方式A) — the ``mcp-proxy-for-aws-cli`` stdio
  proxy in ``mcp_servers`` plus pre-approved ``allowed_tools``. AWS's example runs it
  with ``uvx …@latest``; the image installs a pinned copy instead, so a cold start
  never downloads it (design Q15).

Only the tools the spec opens are exposed to the model (``AgentContextRef.tools``).
The per-agent IAM policy (`services/agent_iam.py`) grants every AWS Context read
action on that one Agent Context's ARN — agentic retrieval runs search, traversal
and SQL as the caller — plus read on the sources AWS Context reads with the caller's
credentials (``sources``, resolved at save from connections without a data access
role). Nothing writes to the Agent Context: change sets, curation proposals and
``PutTrace`` are not offered (design Q5).
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.core.iam_literals import is_iam_literal

# The MCP server / tool group name every method mounts the Agent Context under.
SERVER_NAME = "aws_context"
MCP_SIGNING_SERVICE = "context-mcp"
# The read tools an agent may open, by AWS Context operation name. AgenticRetrieveStream
# is the default (a cited answer in one call); the others are the low-level tools an
# agent that plans its own retrieval uses.
DEFAULT_TOOL = "AgenticRetrieveStream"
READ_TOOLS = ("AgenticRetrieveStream", "SearchAgentContext", "TraverseAgentContext", "ExecuteSql")
GATEWAY_TOOLS = (*READ_TOOLS, "AgenticRetrieve")
GATEWAY_TARGET = "ac"
SUPPORTED_METHODS = ("harness", "zip_runtime", "container")
# The pinned packages (design Q15): the in-process client stays on mcp < 2, which the
# Strands images cap (mcp-proxy-for-aws 2.x needs mcp 2.x); the stdio CLI runs in its
# own virtualenv in the container image, so its own pins never meet the agent's.
STRANDS_REQUIREMENT = "mcp-proxy-for-aws>=1.8,<2"
CLI_PACKAGE = "mcp-proxy-for-aws-cli==2.0.0"
CLI_VENV = "/opt/mcp-proxy"
CLI_COMMAND = f"{CLI_VENV}/bin/mcp-proxy-for-aws-cli"
# AWS's documented proxy timeouts for agentic retrieval (seconds).
READ_TIMEOUT_S = 310
TOOL_TIMEOUT_S = 360
ADDENDUM_HEADING = "## Agent Context (AWS Context)"


def mcp_endpoint(region: str) -> str:
    """The AWS-hosted MCP server serving every Agent Context in ``region``."""
    return f"https://context-mcp.{region}.api.aws/mcp"


def agent_context_arn(partition: str, region: str, account_id: str, agent_context_id: str) -> str:
    return f"arn:{partition}:context:{region}:{account_id}:agent-context/{agent_context_id}"


def ref_of(spec: Mapping[str, Any] | Any) -> Any:
    """The spec's ``agent_context`` (an ``AgentContextRef`` or its stored dict), or None."""
    if isinstance(spec, Mapping):
        return spec.get("agent_context")
    return getattr(spec, "agent_context", None)


def _field(ref: Any, name: str, default: Any = None) -> Any:
    if isinstance(ref, Mapping):
        return ref.get(name, default)
    return getattr(ref, name, default)


def agent_context_id(spec: Mapping[str, Any] | Any) -> str:
    ref = ref_of(spec)
    return str(_field(ref, "agent_context_id", "") or "") if ref is not None else ""


def opened_tools(spec: Mapping[str, Any] | Any) -> list[str]:
    """The AWS Context operations the spec opens, in ``READ_TOOLS`` order."""
    ref = ref_of(spec)
    if ref is None:
        return []
    wanted = set(_field(ref, "tools", None) or [DEFAULT_TOOL])
    return [name for name in GATEWAY_TOOLS if name in wanted]


def gateway_id(spec: Mapping[str, Any] | Any) -> str:
    ref = ref_of(spec)
    if _field(ref, "via") != "gateway":
        return ""
    ident = _field(ref, "gateway_id")
    if not ident:
        raise ValueError("unresolved Agent Context Gateway")
    return ident


def _prefix(spec: Mapping[str, Any] | Any) -> str:
    return f"{GATEWAY_TARGET}___" if _field(ref_of(spec), "via") == "gateway" else ""


def mcp_tool_names(spec: Mapping[str, Any] | Any) -> list[str]:
    """The MCP server's names for the opened tools (``context___<Operation>``)."""
    return [f"{_prefix(spec)}context___{name}" for name in opened_tools(spec)]


def iam_actions(spec: Mapping[str, Any] | Any) -> list[str]:
    """Every AWS Context read action, whichever tools are opened: agentic retrieval
    runs search, traversal and SQL as the caller (live 2026-12-05: an
    AgenticRetrieveStream-only grant answered "missing context:SearchAgentContext").
    The tools the model can call are still only the opened ones (tool filters)."""
    return [f"context:{name}" for name in READ_TOOLS] if opened_tools(spec) else []


def source_grants(spec: Mapping[str, Any] | Any) -> dict[str, list[str]]:
    """What the agent's role must read of the Agent Context's sources (the server-
    owned ``sources`` the save path resolved): knowledge base ARNs, Glue database ARNs
    with their tables, and the tables' S3 prefixes (objects) and buckets."""
    ref = ref_of(spec)
    out: dict[str, list[str]] = {"kb": [], "glue": [], "s3_objects": [], "s3_buckets": []}
    if ref is None:
        return out
    for source in _field(ref, "sources", None) or []:
        kind = _field(source, "kind", "")
        arn = str(_field(source, "arn", "") or "")
        if not is_iam_literal(arn):
            continue
        if kind == "knowledge_base" and arn:
            out["kb"].append(arn)
        elif kind == "glue_database" and arn:
            # arn:<p>:glue:<region>:<account>:database/<db> → its catalog and tables
            head, _, database = arn.partition(":database/")
            out["glue"] += [f"{head}:catalog", arn, f"{head}:table/{database}/*"]
            partition = arn.split(":")[1]
            for location in _field(source, "s3_locations", None) or []:
                # a table's location is whatever its owner typed
                if not is_iam_literal(str(location)):
                    continue
                bucket, _, key = str(location).removeprefix("s3://").partition("/")
                out["s3_objects"].append(f"arn:{partition}:s3:::{bucket}/{key}*")
                out["s3_buckets"].append(f"arn:{partition}:s3:::{bucket}")
    return {k: list(dict.fromkeys(v)) for k, v in out.items()}


def source_statements(grants: dict[str, list[str]], sid: str = "AgentContext") -> list[dict]:
    """IAM statements for ``source_grants`` (shared by the agent policy and the
    isolated-project boundary, so the ceiling always covers the grant). A missing
    kind is no grant."""
    grants = {k: list(grants.get(k) or []) for k in ("kb", "glue", "s3_objects", "s3_buckets")}
    out: list[dict[str, Any]] = []
    if grants["kb"]:
        out.append({"Sid": f"{sid}Kb", "Effect": "Allow",
                    "Action": ["bedrock:Retrieve", "bedrock:GetDocumentContent"],
                    "Resource": grants["kb"]})
    if grants["glue"]:
        out.append({"Sid": f"{sid}Glue", "Effect": "Allow",
                    "Action": ["glue:GetDatabase", "glue:GetTable", "glue:GetTables",
                               "glue:GetPartition", "glue:GetPartitions"],
                    "Resource": grants["glue"]})
    if grants["s3_objects"]:
        out.append({"Sid": f"{sid}S3Read", "Effect": "Allow", "Action": ["s3:GetObject"],
                    "Resource": grants["s3_objects"]})
        out.append({"Sid": f"{sid}S3List", "Effect": "Allow",
                    "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
                    "Resource": grants["s3_buckets"]})
    return out


# ── how each method names the tools the model sees ───────────────────────────

# A Harness names a remote_mcp server's tools ``<server>_<tool>`` (live 2026-09-29,
# `harness_tool_access.qualify_remote_selectors`).
HARNESS_TOOL_PREFIX = f"{SERVER_NAME}_"
# Strands keeps the server's own names; Claude Code prefixes ``mcp__<server>__``.
STRANDS_TOOL_PREFIX = ""
CLAUDE_TOOL_PREFIX = f"mcp__{SERVER_NAME}__"
TOOL_PREFIX = {
    "harness": HARNESS_TOOL_PREFIX,
    "zip_runtime": STRANDS_TOOL_PREFIX,
    "container": CLAUDE_TOOL_PREFIX,
}


def prompt_addendum(spec: Mapping[str, Any] | Any, method: str | None = None) -> str:
    """The system-prompt section a bound agent is deployed with, or ''.

    AWS's guide asks for the Agent Context's id in the agent's instructions so the
    model passes ``agentContextId`` without being asked. Keep the wording stable:
    ``deployer/harness.strip_generated_prompt`` removes exactly this text from a prompt
    read back from AWS, and a change only reaches an agent on its next deploy."""
    ref = ref_of(spec)
    ident = agent_context_id(spec)
    if ref is None or not ident:
        return ""
    method = method or str(_field(spec, "method", "") if isinstance(spec, Mapping)
                           else getattr(spec, "method", ""))
    prefix = TOOL_PREFIX.get(method, "")
    name = str(_field(ref, "name", "") or "")
    tools = opened_tools(spec)

    def tool(op: str) -> str:
        return f"`{prefix}{_prefix(spec)}context___{op}`"

    label = f'"{name}" ' if name else ""
    lines = [
        "",
        "",
        ADDENDUM_HEADING,
        f"Business context (terms, metrics, rules and the data behind them) comes from the "
        f"Agent Context {label}(agentContextId `{ident}`), through the tools "
        f"{', '.join(tool(op) for op in tools)}.",
        f"- Always pass agentContextId `{ident}` to every AWS Context tool.",
    ]
    if "AgenticRetrieveStream" in tools:
        lines.append(
            f"- For a business question, call {tool('AgenticRetrieveStream')} with the "
            "question in the user's words; it plans the retrieval, queries the sources and "
            "returns a cited answer."
        )
    if "SearchAgentContext" in tools:
        lines.append(
            f"- Use {tool('SearchAgentContext')} to find the entities a question is about, "
            + (f"and {tool('TraverseAgentContext')} to follow their relationships."
               if "TraverseAgentContext" in tools else "then answer from them.")
        )
    if "ExecuteSql" in tools:
        lines.append(
            f"- Use {tool('ExecuteSql')} only for one read-only SQL query over the tables the "
            "Agent Context names."
        )
    lines.append(
        "- Ground the answer in what the tools return and cite its sources. If a tool "
        "answers with an access error, say the agent cannot reach that data; never invent "
        "the answer."
    )
    return "\n".join(lines)


# ── Harness ──────────────────────────────────────────────────────────────────


def harness_tool(region: str, spec: Any = None) -> dict[str, Any]:
    """The ``remote_mcp`` HarnessTool: SigV4 with the Harness execution role."""
    gid = gateway_id(spec)
    return {
        "type": "remote_mcp",
        "name": SERVER_NAME,
        "config": {
            "remoteMcp": {
                "url": (f"https://{gid}.gateway.bedrock-agentcore.{region}.amazonaws.com/mcp"
                        if gid else mcp_endpoint(region)),
                "outboundAuth": {
                    "awsIam": {"service": "bedrock-agentcore" if gid else MCP_SIGNING_SERVICE,
                               "region": region},
                },
            }
        },
    }


def harness_selectors(spec: Mapping[str, Any] | Any) -> list[str]:
    """``allowedTools`` selectors for exactly the opened tools (the remote_mcp names
    are qualified, so ``@aws_context/aws_context_context___…``)."""
    return [f"@{SERVER_NAME}/{HARNESS_TOOL_PREFIX}{name}" for name in mcp_tool_names(spec)]


# ── Strands (zip_runtime) ────────────────────────────────────────────────────

STRANDS_TEMPLATE = Path(__file__).parent / "agent_context_tools.py.tmpl"
_STRANDS_MARKER = "__LAUNCHPAD_AGENT_CONTEXT__"


def render_strands_source(spec: Mapping[str, Any] | Any) -> str:
    """The MCP client block to inline into a Strands runtime, or '' when the spec binds
    no Agent Context. Its only baked values are identifiers (visible in the code
    view): ``AGENT_CONTEXT = {"agent_context_id": …, "tools": [context___…]}``."""
    ident = agent_context_id(spec)
    if not ident:
        return ""
    baked = {"agent_context_id": ident, "tools": mcp_tool_names(spec)}
    if gid := gateway_id(spec):
        baked["gateway_id"] = gid
    source = STRANDS_TEMPLATE.read_text(encoding="utf-8").strip()
    return source.replace(_STRANDS_MARKER, repr(baked))


# ── Claude Agent SDK container ───────────────────────────────────────────────


def claude_allowed_tools(spec: Mapping[str, Any] | Any) -> list[str]:
    return [f"{CLAUDE_TOOL_PREFIX}{name}" for name in mcp_tool_names(spec)]


def render_claude_source(spec: Mapping[str, Any] | Any) -> str:
    """The container's stdio MCP server builder, or '' without an Agent Context.

    Built at runtime, not baked as a literal: the proxy needs the runtime's own AWS
    credential variables (AgentCore Runtime hands the container role credentials
    through the environment), which an MCP stdio server does not inherit unless
    they are passed in ``env``."""
    if not agent_context_id(spec):
        return ""
    gid = gateway_id(spec)
    endpoint = (f"https://{gid}.gateway.bedrock-agentcore.{{region}}.amazonaws.com/mcp"
                if gid else "https://context-mcp.{region}.api.aws/mcp")
    service = "bedrock-agentcore" if gid else MCP_SIGNING_SERVICE
    return f'''def _agent_context_mcp_servers() -> dict[str, Any]:
    """Sign for the selected endpoint with the runtime role using the pinned proxy."""
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""
    if not region:
        return {{}}
    env = {{k: v for k, v in os.environ.items() if k.startswith("AWS_")}}
    env["AWS_REGION"] = region
    return {{
        {SERVER_NAME!r}: {{
            "type": "stdio",
            "command": {CLI_COMMAND!r},
            "args": [
                f"{endpoint}",
                "--service", {service!r}, "--region", region,
                "--read-timeout", {str(READ_TIMEOUT_S)!r},
                "--tool-timeout", {str(TOOL_TIMEOUT_S)!r},
            ],
            "env": env,
        }}
    }}


'''


def dockerfile_lines() -> str:
    """The image step installing the pinned stdio proxy in its own virtualenv."""
    return (
        "# AWS Context MCP proxy (SigV4 as context-mcp), pinned and isolated from the\n"
        "# agent's own packages; launched as a stdio MCP server by the Claude CLI\n"
        f"RUN python -m venv {CLI_VENV} \\\n"
        f"    && {CLI_VENV}/bin/pip install --no-cache-dir {CLI_PACKAGE}\n"
    )
