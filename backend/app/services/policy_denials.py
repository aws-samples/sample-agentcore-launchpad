"""Recognise an AgentCore Gateway Cedar denial in the text a tool call returns.

The Gateway answers a denied ``tools/call`` with JSON-RPC error ``-32002``

    "Tool Execution Denied: Tool call not allowed due to policy enforcement [<reason>]"

where ``<reason>`` is e.g. ``No policy applies to the request (denied by default).``
or ``Policy evaluation denied due to <policy-id>``. Policy Test sees the structured
error; a Managed Harness flattens it into its toolResult text
(``Tool execution failed: Tool Execution Denied: …``, captured live 2026-10-07), so
the text signature is the only signal on the Chat path.

A guardrail policy that blocks a tool *result* (``interruptOutput`` /
``suppressOutput``) answers with the same JSON-RPC code but a different text —

    "Output blocked by policy: Policy evaluation denied due to <policy-id>"

(HTTP 403, captured live 2026-12-02). That is still a policy decision, on the
response instead of the request, so it is recognised with ``stage: "output"``. The
text cannot tell an interrupt from a suppress; ``guardrail_outcome`` resolves that
from the determining policy's effect when the caller knows it. ``redactOutput`` /
``redactInput`` never fail a call — the content arrives masked (``{EMAIL}``) — so
they have no denial signature at all.

Detection is deliberately conservative: anything that does not carry the signature
is not a denial, so a reworded message loses the card rather than inventing one.
"""

import re
from typing import Any

# JSON-RPC error code the Gateway returns for a Cedar denial.
POLICY_DENIED_RPC_CODE = -32002
DENIED_MARKER = "tool execution denied"
OUTPUT_BLOCKED_MARKER = "output blocked by policy"
DETERMINING_POLICY_RE = re.compile(
    r"Policy evaluation denied due to ([A-Za-z0-9][A-Za-z0-9_-]*)",
    re.IGNORECASE,
)
_DENIAL_RE = re.compile(
    r"Tool Execution Denied:\s*Tool call not allowed due to policy enforcement"
    r"(?:\s*\[(?P<reason>[^\]]*)\])?",
    re.IGNORECASE,
)


_OUTPUT_BLOCK_RE = re.compile(
    r"Output blocked by policy:\s*(?P<reason>[^\]\n\"}]*)",
    re.IGNORECASE,
)
# A masked finding is replaced by `{LABEL}`: the entity type for Bedrock Guardrails
# (`{EMAIL}`), the policy's category for a third-party check (`{EMAIL_ADDRESS}`).
REDACTION_LABEL_RE = re.compile(r"\{([A-Z][A-Z0-9_]{1,63})\}")


def determining_policy_id(message: str) -> str | None:
    match = DETERMINING_POLICY_RE.search(message)
    return match.group(1) if match else None


def parse_output_block(text: Any) -> dict[str, Any] | None:
    """``{reason, policy_id}`` when a guardrail blocked a tool result, else None."""
    if not isinstance(text, str):
        return None
    match = _OUTPUT_BLOCK_RE.search(text)
    if match is None:
        return None
    reason = (match.group("reason") or "").strip()
    return {"reason": reason, "policy_id": determining_policy_id(reason)}


def parse_tool_denial(text: Any) -> dict[str, Any] | None:
    """``{reason, policy_id, stage}`` when ``text`` is a Gateway policy denial, else None.

    ``stage`` is ``"input"`` for a refused call and ``"output"`` for a guardrail
    that blocked the call's result.
    """
    if not isinstance(text, str):
        return None
    match = _DENIAL_RE.search(text)
    if match is not None:
        reason = (match.group("reason") or "").strip()
        return {"reason": reason, "policy_id": determining_policy_id(reason), "stage": "input"}
    blocked = parse_output_block(text)
    if blocked is not None:
        return {**blocked, "stage": "output"}
    return None


def redaction_labels(text: Any, categories: set[str] | None = None) -> list[str]:
    """The ``{LABEL}`` masks in ``text`` (optionally only those in ``categories``)."""
    if not isinstance(text, str):
        return []
    labels = dict.fromkeys(REDACTION_LABEL_RE.findall(text))
    return [label for label in labels if categories is None or label in categories]
