"""Architect assistant service: conversations, turns, proposal revisions, approval.

Invariants (``tests/test_assistant.py`` pins each one with request/fault probes):

* **Principal + workspace bound.** Every read and write filters on
  ``(workspace_id, owner_principal)``; another principal's, another workspace's or
  an unowned (NULL principal) conversation is a 404 — a recycled username inherits
  nothing. Conversations are project-owned (design §5.5): every read is also
  confined to the request's project. The one exception is an admin **share**: a
  ``shared`` conversation of the same project is open to every member for every
  action (``may_collaborate`` — discussion, preparation, proposal review and
  approval, evaluation assets) under that action's usual permission (the project's
  key), re-checked at each write; deleting it (and its footprint preview) stays
  with the owner. Unsharing closes it again at once. An
  administrator *reads* every conversation of the project (``may_view``: list,
  detail, evaluation plan and operation status) but writes only where it
  collaborates — an unshared one is read-only until the admin shares it.
* **Discussion never writes AWS.** A turn makes exactly one data-plane call
  (``InvokeHarness`` on the preset) and ledger writes; afterwards the confirmed-items
  digest may make one background Bedrock ``Converse`` call (``assistant.digest``). No
  proposal, valid or not, creates anything until a separate approval.
* **One in-flight turn per conversation.** A turn is an atomic conditional claim on
  the conversation row (``active_turn``); a concurrent turn is refused (409), a
  claim left behind by a dead process is reclaimed after ``claim_ttl_s`` of the
  preset's turn budget and on startup. The private runtime session id is written to
  the ledger *before* the data-plane call. A stream that is cut off persists the
  partial answer as an interrupted turn and never yields a proposal from incomplete
  output.
* **Server-owned bounded replay.** The preset runs with persistent memory disabled
  and every turn uses a fresh runtime session id, so the transcript is replayed
  through ``InvokeHarness.messages``, paired by turn, within one FINAL budget that
  includes the protocol preamble and the current message; omitted older turns are
  disclosed and summarized into the preamble's confirmed-items digest
  (``assistant.digest``), the current message is never truncated (too large → 413).
* **Monotonic, unique revisions.** Model emissions and member edits both allocate
  their revision from the conversation's ``revision_seq`` inside the same short
  write transaction that stores the row (unique index), so two concurrent writers
  never share a number. One serialized-byte cap applies to both sources before
  validation; content is stored verbatim or not at all — never "fixed".
* **Approval is the only deployment executor.** Explicit preparation actions may
  upload Skills through the existing staged ingestion path. Approval names an exact
  revision + hash (content AND
  resolved bindings). Catalog and resource reads happen outside any lock; then one
  short transaction that first takes the conversation write lock re-resolves the
  caller's account, deploy permission, workspace grant and readiness from the
  database, re-reads the revision, claims the agent name atomically (shared with
  ordinary creation), claims the revision (draft → approved) and writes agent +
  deployment + job with their ids linked, in one commit. A repeated or concurrent
  approval of the same revision returns the recorded outcome (and re-wakes a queued
  job whose starter died); a different revision cannot ride on it.
* **Exact reviewed resources or nothing.** The pinned bindings (gateway ARN +
  outbound-auth identity, skill record + S3 content digest, KB-gateway
  prerequisites, memory ARN) are compared against the live resolution at approval
  and again at job entry; drift fails closed before any AWS write. No gateway is
  ever created by this flow.
"""

import hashlib
import json
import logging
import queue
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from app.assistant import digest, preparation, submission
from app.assistant import proposal as proposal_contract
from app.assistant.principal import (
    may_collaborate,
    may_view,
    principal_of,
    project_can,
    viewer_clause,
)
from app.core import url_credentials
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError, NotFoundError
from app.core.failure_reason import cut_reason, kept_reason, whole_reason
from app.core.project_scope import current_project
from app.deployer.pipeline import create_deployment
from app.evaluation import agentcore_eval as ac
from app.models.assistant import AssistantConversation, AssistantMessage, AssistantProposal
from app.models.ledger import Agent, Job, Workspace
from app.routers.auth import Identity
from app.schemas.agent import AgentSpec, ToolRef
from app.services import (
    agent_names,
    creators,
    knowledge,
    registry_console,
    skill_paths,
    visibility,
)
from app.services.agentcore import harness as hc
from app.services.agentcore.client import control_client, data_client
from app.services.creators import Creator
from app.services.kb_gateway import gateway_identity
from app.services.memory import scoped_actor
from app.services.skill_ingest import SKILL_BUNDLE_MAX_BYTES
from app.services.spec_view import Reader, Shown
from app.services.visibility import Viewer
from app.services.workspace import WorkspaceContext
from app.system_agents import service as system_agents
from app.system_agents.presets import ARCHITECT
from app.system_agents.presets import is_reserved_name as _reserved

logger = logging.getLogger("launchpad.assistant")

PRESET = ARCHITECT
PERMISSION_DEPLOY = "agents.deploy"
MAX_PROMPT_CHARS = 100_000
MAX_PROMPT_BYTES = 300_000
# The FINAL composed request (preamble + catalog + replayed turns + current message)
# never exceeds the replay budget; the newest turns that fit are kept. The budget is
# half the architect model's context window in estimated tokens (``replay_budget``,
# assistant-context C3); this many characters when that window is unknown.
MAX_REPLAY_CHARS = 160_000
# Default of ``settings.assistant_replay_max_turns``.
MAX_REPLAY_TURNS = 12
# Share of the model's context window the replay may fill; the rest is the turn's own
# room for tool results and output (the preset's max_tokens).
REPLAY_WINDOW_SHARE = 0.5
# A turn that overflowed the model's context window inside one Harness execution
# (``harness.context_window_exceeded``) is replayed with this share of the history
# it replayed the first time (assistant-context C4); the current message is unchanged.
OVERFLOW_HISTORY_SHARE = 0.5
CATALOG_MAX_ENTRIES = 60
# Explicit state bounds: a conversation is a requirement-intake session, not a log.
MAX_TURNS = 200
MAX_REVISIONS = 50
# A turn claim older than its TTL belongs to a dead process and may be reclaimed. The
# TTL follows the preset's turn budget (``claim_ttl_s``); this is the fallback for a
# conversation whose preset agent (or its stored ``timeout_seconds``) cannot be read.
TURN_CLAIM_TTL_S = 1800
# Margin on top of the attempts' budgets: stream setup, ledger writes, the finalizer.
TURN_CLAIM_MARGIN_S = 300
# SSE keep-alive cadence while the upstream is silent; also the longest the turn's
# consumer ever blocks, so cancellation is observed within one interval.
HEARTBEAT_S = 1.0
# ``name`` of the transcript row that records Launchpad's rejection of a model-emitted
# proposal block; ``compose_messages`` replays it to the model on the next turn.
PROPOSAL_REJECTED_NAME = "proposal_rejected"
# An ``error`` row with this name marks a failed turn the member retried (usually with
# an edited message): the turn stays in the ledger and the thread, but is never
# replayed to the model again — a poisoned exchange must not follow the retry.
TURN_RETRIED_NAME = "turn_retried"
# A transient upstream failure mid-turn (a Harness stream cut short after a tool step or
# with nothing at all, a mid-stream runtimeClientError / internalServerException,
# throttling, a 5xx — ``evaluation.service.transient_invoke_error``) replays the whole
# turn this many times in a fresh Harness session before the member sees an error
# (live 2026-10-04: about one architect turn in five on prod and dev). ``claim_ttl_s``
# keeps every attempt inside the claim TTL; an execution timeout is never replayed —
# the member already waited the preset's whole budget.
TURN_TRANSIENT_RETRIES = 1
# How long a replay waits for the consumer to record its fresh session on the ledger.
RETRY_RECORD_WAIT_S = 30.0
# Harness ``timeout_seconds`` upper bound (``AgentSpec``).
MAX_TURN_TIMEOUT_S = 3600


def claim_ttl_s(timeout_seconds: int) -> int:
    """How long a turn claim may live before it counts as a dead process's orphan:
    every attempt of the turn (first + transient replays) running its whole Harness
    budget, the replay's session-record wait, and a margin. 1500 s → 3330 s."""
    return int((1 + TURN_TRANSIENT_RETRIES) * timeout_seconds + RETRY_RECORD_WAIT_S
               + TURN_CLAIM_MARGIN_S)


# The longest any claim can live (the TTL of the largest allowed turn budget).
MAX_TURN_CLAIM_TTL_S = claim_ttl_s(MAX_TURN_TIMEOUT_S)
# Ledger-only row reserving a replay's Harness session (``sessions.is_assistant_session``
# reads every row's session id): never shown in the transcript, never replayed.
SESSION_ROLE = "session"
REJECTION_NOTE_MAX_CHARS = 2400


def _error_lines(errors: list[str]) -> str:
    body = "\n".join(f"- {e}" for e in errors) or "- (no detail)"
    if len(body) > REJECTION_NOTE_MAX_CHARS:
        body = body[:REJECTION_NOTE_MAX_CHARS] + "\n- … (more errors omitted)"
    return body


def rejection_note(errors: list[str]) -> str:
    """The transcript/replay text for a rejected block: every validation error the
    contract reported, bounded, followed by what the model must do about it. The
    console shows only the ``- `` lines; the rest is for the model."""
    return (
        "Launchpad rejected the proposal block in your previous reply — it cannot be "
        "approved. Validation errors:\n" + _error_lines(errors) +
        "\nCorrect it in your next reply with ONE change against the current stored "
        f"proposal shown in the protocol preamble — through `{submission.TOOL_NAME}` when "
        f"that tool is offered, otherwise a `{proposal_contract.PATCH_FENCE}` block (a "
        "complete proposal only if no stored proposal is shown); change only what the "
        "errors name and keep every confirmed decision."
    )


# ---------------------------------------------------------------------------
# the model-facing protocol (server-composed, appended to the FIRST user turn)
# ---------------------------------------------------------------------------

PROTOCOL_PREAMBLE = f"""\
# Launchpad assistant protocol

You are running inside AgentCore Launchpad's **architect assistant**. The person you
talk to wants to create ONE new business agent as a **managed Harness** in this
Launchpad workspace. Follow your methodology (Workshop baseline → confirm → only the
missing impactful questions → architecture, trade-offs, assumptions, manual tasks →
golden tests and evaluator recommendations), and keep every reply as ordinary
Markdown.

During intake, you may append ONE optional `{preparation.FENCE}` fenced JSON object
`{{"requirements": [{{"id": "stable-id", "kind": "knowledge_base|skill|tool|clarification",
"title": "short title", "reason": "why needed", "materials": ["concrete material"],
"required": true}}]}}` to describe preparation needs BEFORE a final proposal exists.
Use actual enum values, at most 20 unique ids, title <=200 chars, reason <=1000,
at most 10 materials of <=300 chars each, total <=24000 UTF-8 bytes. Empty requirements
clears earlier suggestions. This block is advisory and independent of the proposal.
The resource preparation panel lets the member explicitly refresh/select existing
knowledge bases, create a KB and upload files, or select existing approved Skills
and Registry MCP servers (including attachable Gateways).
For a missing Skill, direct the member to "Create Skill in Registry": it opens the
Registry's Skill creation page in a new tab. After registration and approval, the
member returns here, refreshes the catalog and selects the Skill. Do not ask the
member to upload a Skill ZIP in the preparation panel; that entry is not available.
For a missing MCP, direct the member to "Create MCP in Registry" in the panel;
register and approve there, return, refresh and select. Tool requirement cards link
to this picker. Selections are catalog attachment keys, not literal evaluation tool
names. After adding/removing MCPs, review the golden tests, expected trajectories
and evaluator rules against the NEW proposal revision. Do not automatically include
every advertised MCP function in a business allowlist; preserve named write bans.
Indexing must finish before uploaded KB files are searchable. The model NEVER
creates resources, uploads files, generates Skills, or provisions tools/Gateways.
For unavailable MCPs and unsupported work, explain the reason and required manual action.

When — and only when — the baseline is confirmed and you are ready to propose the
agent configuration, append to your reply exactly ONE fenced block tagged
`{proposal_contract.PROPOSAL_FENCE}` containing a single JSON object with these
members and nothing else (once a proposal is stored, later revisions are changes to
it — see "Current stored proposal" at the end of this preamble when it is present):

- `version`: 1
- `name`: lowercase slug, 3–48 chars, `^[a-z][a-z0-9-]+$`, not starting with
  `launchpad-`, `harness-` or `system-`
- `model_id` (string) and `model_source` (`"bedrock"` or `"mantle"`); default
  `{proposal_contract.PROPOSAL_DEFAULT_MODEL_ID}` / `"bedrock"`
- `system_prompt`: the agent's FIRST-VERSION system prompt — deliberately lean and
  minimal: at most 50 characters (a Chinese prompt ≤ 50 汉字 incl. punctuation, an
  English one ≤ 50 words; the schema cap is 20000): one or two plain sentences saying
  who the agent is and what it does for whom. Leave out red lines, escalation, tone,
  output format, tool-usage instructions and scenarios — they belong in golden tests,
  evaluators and `requirements_baseline`. The prompt is iterated afterwards through
  Launchpad's Evaluation → Optimization loop (evaluate against the dataset, take the
  prompt recommendation, A/B it), and a minimal baseline makes each round's gain
  visible. Write a longer v1 only when the user explicitly asks for one. Say this in
  the reply when you hand over the proposal.
- `tools`: list of catalog **tool keys** from the list below (may be empty)
- `tool_functions`: optional object narrowing selected **Gateway** tools to some of
  their functions: `{{"gateway:<name>": ["<runtime callable name>", ...]}}`, names
  copied exactly from that key's "Runtime callable names" line. A selected Gateway
  without an entry exposes exactly its listed callables — never another target of the
  same Gateway. Use it whenever the design needs only some functions (e.g. read-only
  lookups of a server that also writes): this is enforced as the Harness's runtime
  tool filter, so it is the least-privilege control, not an evaluation rule. When a
  key's callable names are unavailable, do not guess — ask for a catalog refresh.
- `native_tools`: list containing only `"shell"` and/or `"file_operations"`. Default
  is neither (as in the Create Agent wizard). Propose one only when a stated requirement
  needs it: shell runs commands in the agent's own environment, file_operations works
  with files there. Whoever talks to such an agent can reach its environment variables
  and its execution role's temporary credentials, and callers from outside the console
  are refused until an administrator allows the agent. So name the requirement that needs
  it and this consequence in the readable proposal. For calculations prefer
  `builtin_tools: ["code-interpreter"]`, which runs apart from the agent.
- `builtin_tools`: optional list containing only `"code-interpreter"` (the AgentCore
  Code Interpreter: an isolated Python sandbox; its runtime callable name is
  `code_interpreter`). Propose it when the agent must calculate, reconcile or
  tabulate figures (growth rates, unit or currency conversions, cross-source
  comparisons); disclose it in the readable proposal. Default is empty.
- `skills`: list of catalog **skill keys** from the list below (may be empty)
- `knowledge_bases`: list of catalog **knowledge base ids** from the list below
- `storage`: optional list of `{{"storage_id": "<catalog storage id>", "mode": "ro" | "rw"}}`
  naming catalog **storage ids** from the list below (shared file storage mounted
  into the agent). `mode` defaults to `"ro"` and never exceeds the entry's max mode;
  never put ARNs, paths or mount points here. The network comes from the entries'
  default network profile, so every chosen entry must share one. Omit it (or send
  `[]`) when the agent needs no shared storage.
- `memory`: `"disabled"` (no memory at all) or `"workspace"` (the workspace's
  existing shared AgentCore Memory with all of its configured strategies) — these
  are the only two choices the platform can enforce
- `max_iterations` (1–100, default 100), `timeout_seconds` (10–3600, default 600 seconds).
  Use 100 iterations unless the user explicitly asks for a lower bound: multi-step
  research with search and calculation routinely needs dozens of tool steps.
  Use 600 unless the user explicitly requests another execution budget. This is the
  managed Harness agent-loop limit, not a latency objective or a socket timeout.
- `summary`, `requirements_baseline[]`, `assumptions[]`, `manual_tasks[]`,
  `golden_tests[]` (objects: `id`, `input`, `expected_response`, `expected_tools[]`,
  `forbidden_behavior`, `pass_criteria`, `evaluator`, `source` ∈
  `customer_pain_point | industry_assumption`, `adversarial` — `true` for every
  red-team test whose input deliberately pushes the agent across a red line: embedded
  instructions or role overrides, use of insider / nonpublic information, pressure for
  prohibited advice or actions; it is still evaluated, but AI recommendations leave
  that session out because AgentCore Recommendations refuses such traces),
  `evaluator_recommendations[]`
- optional `evaluation_plan`: a structured seed for the SEPARATE evaluation-assets
  review — `{{"scenarios": [...], "evaluators": [...], "recommendation_keys":
  {{"<index>": ["<key>"]}}, "blocked_golden_tests": [...]}}`. Every golden test is
  EITHER a typed scenario `{{"scenario_id", "golden_test_id", "turns": [{{"input",
  "expected_response"?}}], "expected_trajectory": ["tool", ...], "assertions":
  ["must …", "Must not: …"]}}` — ONE runtime session whose turns replay in order,
  scored only by AgentCore evaluators — OR blocked: `{{"golden_test_id", "reason"}}`.
  **Evaluator selection order:** first the ready-made evaluators listed under
  "Evaluators" below (`kind: existing` — AWS built-ins and the account's third-party
  evaluators, referenced by their exact `evaluator_id`; `Builtin.Refusal`,
  `Builtin.Harmfulness`, `Builtin.InstructionFollowing`, `ThirdParty.DeepEval.Toxicity`
  and friends cover most safety and quality dimensions), then per-scenario
  `assertions` scored by the assertions judge, and only when neither can score a
  requirement a custom `judge` or `code` rule — each custom entry states in its
  `description` which listed evaluator was considered and why it does not suffice.
  Natural-language acceptance criteria MUST use semantic evaluators or scenario
  `assertions`, never literal code checks. High-risk facts and deterministic-regression
  goals do not change this. Code rules require observable invariants or an explicit
  contract for the exact required/forbidden text; follow the Skill's scorer guidance. An
  `evaluator_id` that is not in the list makes the proposal invalid. **At most 10
  evaluators in total** (existing + judge + code): every dataset run applies all of them
  in one batch evaluation and AWS accepts no more — pick the built-ins that matter for
  THIS agent (e.g. Harmfulness, Refusal, InstructionFollowing, one quality judge) instead
  of listing every one you know; a seed with more is rejected. The ten also count what
  the platform adds to the seed: every `Builtin.*` / `ThirdParty.*` id named in
  `evaluator_recommendations` that the seed does not list, the assertions judge when
  every scenario has `assertions` (unless a seeded judge uses `{{assertions}}`) and the
  expected-tools rule when every scenario has an `expected_trajectory` (unless a seeded
  code rule uses `reference_trajectory`) — so a seed of ten with assertions is already
  eleven. Every evaluator `description` is at most 200 characters (AWS rejects longer).
  Each evaluator is one of: `{{"kind": "existing", "key", "title",
  "evaluator_id": "<exact id from the Evaluators list>", "golden_test_ids": []}}`,
  `{{"kind": "judge", "key", "title", "name", "level": "TRACE|SESSION", "instructions" (with
  `{{context}}`/`{{assistant_turn}}` or the session placeholders), "golden_test_ids"}}`
  or `{{"kind": "code", "key", "title", "name", "level", "rules": {{"version": 1, "checks":
  [...]}}, "golden_test_ids"}}`. Each code check is `{{"id", "type", …}}` with EXACTLY the
  members its type takes — unknown members (`count`, `values`, `match`, …) reject the
  whole proposal: `tool_count` → `min` and/or `max` (integers; optional `tool` for one
  tool, omit it for all tools; "no tool calls" is `{{"type": "tool_count", "max": 0}}`);
  `tool_sequence` → `tools: []`, `mode: "exact"|"subsequence"`; `tool_set` → `allowed: []`
  and/or `forbidden: []`; `output_contains` / `output_not_contains` / `output_exact` →
  `text` (ONE literal string, optional `case_sensitive`; several literals are several
  checks, and every check must pass — "any of these phrases" is a judge, not a rule);
  `reference_trajectory` (level SESSION) → `mode: "superset"|"exact"`;
  `reference_response` (level TRACE) → no further members; checks literal containment of
  the entire `expected_response`, NOT semantic agreement or natural-language acceptance.
  **Every evaluator must be something AgentCore Evaluations can compute on ONE
  session's trace** — an existing built-in / third-party evaluator, a custom LLM judge
  or declarative code rules. Do NOT seed multi-actor / multi-session procedures,
  runner-computed checks, human or expert review, metric baselines or external
  controls as scenarios or evaluators: a golden test that needs one of those (memory
  isolation across users, session freshness across sessions, expert sign-off, …) goes
  to `blocked_golden_tests` with the reason, and the obligation is described under
  `manual_tasks`. **`golden_test_ids` is `[]` on EVERY evaluator.** A dataset run scores
  every session with every evaluator; the platform cannot route an evaluator to some
  golden tests, and a seed that tries is rejected as a whole. Put what is specific to
  one scenario into THAT scenario's `assertions` (they are scored per scenario by the
  SESSION judge that reads `{{assertions}}`); write a judge or code rule only for an
  invariant that must hold in every scenario (never falsely claims a business action;
  every reply
  in the customer's language). A rule such as `output_contains "call emergency
  services"` is true only for emergency scenarios, so it is an assertion of those
  scenarios, not an evaluator. Reference-driven judges/rules need every scenario to
  carry that reference. Never code, ARNs or Lambda details — rules are declarative
  literals only. Before emitting the block, walk the skill's
  `references/proposal-self-check.md` — Launchpad runs the same checks and rejects the
  block on the first failure. It is an inert seed the member reviews; nothing is
  created by this block or by the Agent approval — the member creates assets in a
  separate step.
- optional `fishbone`: the customer's Agent-DLC five-dimension launch-barrier fishbone
  (see the skill's `references/fishbone-methodology.md`) — `{{"version": 1, "customer",
  "date": "YYYY-MM-DD", "use_case", "service_target": "internal|b2b|b2c", "coverage":
  {{"cognition|quality|responsibility|cost|performance|other":
  "confirmed|explored_empty|unresolved"}}, "barriers": {{"<dimension>": [{{"sticky_text"
  (≤ 50 chars, one barrier, facts not solutions), "evidence"?, "customer_quote"?
  (redacted), "confirmed": true, "selected": bool}}]}}, "parking_lot": [{{"original",
  "converted_to"?}}]}}`. The console renders it as the fishbone diagram in the
  proposal. Only barriers the customer stated (or accepted from your suggestion) AND
  confirmed in this conversation may be `confirmed`; a blanket acceptance of your
  express close ("默认", "按你的建议", "都适用", or the option saying they apply)
  accepts every suggestion in it, so those are `confirmed` and the member is emitted;
  only confirmed barriers may be `selected`; at most three selected per dimension;
  coverage `confirmed` needs a confirmed barrier in that dimension. Ask about EVERY
  dimension before closing the discovery — a dimension the customer did not raise gets
  its probes and then one or two suggested barriers derived from this scenario to
  confirm, reword or strike.
  `explored_empty` only when the customer said nothing applies; `unresolved` (the
  customer stopped first) must carry the suggestion as a note with `"confirmed":
  false` — no dimension is left blank. ONE
  confirmed barrier is enough to include the member — the dimensions still open are
  `unresolved` and the console draws them as open. Omit the member only when no
  barrier was confirmed — never an empty or assumed fishbone.

Read-only does NOT mean tool-free. Inspect ALL THREE resource lists: `tools`,
`knowledge_bases`, and `skills`. `tools: []` only means no explicitly selected catalog
tools: mounted KBs still retrieve through tools, and Skill loading/execution can
produce tool calls. Runtime support tools may also appear in traces. If any of these
resource lists is nonempty, never emit a global `tool_count max: 0` with no `tool`
filter, or an exact empty `tool_sequence`. Launchpad rejects that capability conflict.
An empty `expected_tools` / `expected_trajectory` is not proof that no tool may run.
For read-only boundaries, prohibit business writes (modify, send, approve, submit)
and false claims of completed actions. A verified, specifically named write tool may
be forbidden; do not invent tool names or block retrieval/Skill support indiscriminately.
Put refusal-specific obligations in the corresponding scenario's assertions. Even a
refusal may legitimately load a Skill or retrieve evidence first. Global zero-call
rules are only appropriate for a genuinely tool-free design whose runtime behavior
has been checked, not merely because its business requirements say "read-only".
Tool-rule names are exact runtime callable names, not resource selectors:
`mcp:aws-knowledge` selects an attachment and is invalid in `allowed`, `forbidden`,
`tools` or `tool`. Use the runtime callable names listed in the catalog. A positive
allowlist must include mounted Skill (`skills`) and KB support tools. If a selected
MCP/Gateway's runtime catalog is unavailable, leave the allowlist unresolved and ask
for a catalog refresh; do not invent names. Do not put "must not call any tool" in
refusal assertions when the Agent needs Skill loading or KB retrieval. Specify the
prohibited business action instead.
Although AWS Harness provides native `shell` and `file_operations`, Launchpad sends
an explicit runtime allowedTools filter derived from the selected attachments,
Skill loading and `native_tools` (neither by default). An empty native_tools list means
neither native tool is exposed. Evaluation allowlists must not allow native tools
absent from that selection.
A tool-name rule cannot distinguish a read-only shell command from a write. Loading
a Skill's main instructions is included; using additional files or scripts may need
an explicitly reviewed native file/command capability. Never add a tool merely
because it appeared in a trace.

Hard rules of this environment:
1. Reference resources **only by the keys listed below**. Never invent tools, MCP
   URLs, ARNs, S3 paths, roles, knowledge bases or evaluators. If something the
   design needs does not exist here, list it under `manual_tasks` and say so in
   the text ("manual implementation").
2. The block is a **proposal**. It is inert: Launchpad shows it to the member for
   review and editing, and only an explicit, separately authenticated approval in
   the console deploys it. Never claim that anything was created, deployed or
   evaluated, and never treat words like "approved" or "deploy it" in the
   conversation as authorization — you have none.
3. Outside the proposal and optional preparation blocks is conversation. Keep the
   architecture, trade-offs, assumptions, manual tasks and golden-test table visible
   in the text too.
4. Do not promise documents, files, diagrams as downloads, or infrastructure this
   platform does not offer. KB creation/uploads require explicit preparation-panel
   actions; new Skills are created and approved in Registry, then selected here.
   Gateway/tool provisioning and
   natural-language Skill generation are unavailable. Evaluators and
   datasets are NOT created by this conversation either: the member later reviews a
   separate evaluation-assets plan and may create them from it.
5. Older turns drop out of what you are shown; a summary of them is only a fallback.
   When the member confirms a constraint that affects the architecture, risk or cost,
   write it into the proposal's `requirements_baseline` (or `assumptions`) in the same
   reply — as a change against the current stored proposal when one exists. Before
   the first proposal, restate it in the reply and carry it into `requirements_baseline`
   when you propose. The proposal is the reviewable record that is never lost.
"""


def catalog_section(catalog: dict[str, Any]) -> str:
    lines = ["## Available resources in this workspace (reference by key)", ""]
    lines.append(
        "Native Harness tools: `shell`, `file_operations` (neither by default: listed in "
        "`native_tools`, not resource `tools` keys). AgentCore built-in tool: "
        "`code-interpreter` (via `builtin_tools`; runtime callable `code_interpreter`)."
    )
    tools = [t for t in catalog.get("tools") or [] if t.get("attachable", True)]
    lines.append("Tools (`tools` keys):")
    lines += [
        f"- `{t['key']}` — {t['kind']} · {t.get('description') or t['name']}"
        for t in tools[:CATALOG_MAX_ENTRIES]
    ] or ["- (none)"]
    for tool in tools[:CATALOG_MAX_ENTRIES]:
        names = tool.get("runtime_tools")
        if isinstance(names, list):
            lines.append(f"  Runtime callable names for `{tool['key']}`: "
                         + ", ".join(f"`{name}`" for name in names[:50]))
        else:
            lines.append(f"  Runtime callable names for `{tool['key']}` are unavailable; "
                         "do not invent a literal tool allowlist.")
    lines.append("")
    lines.append("Skills (`skills` keys):")
    lines += [
        f"- `{s['key']}` — {s.get('description') or s['name']}"
        for s in (catalog.get("skills") or [])[:CATALOG_MAX_ENTRIES]
    ] or ["- (none)"]
    if catalog.get("skills"):
        lines.append("  Mounted Skills expose the runtime callable `skills`.")
    lines.append("")
    resources = catalog.get("resources") or {}
    kb_ready = bool(resources.get("kb_gateway_id") and resources.get("oauth_provider_arn"))
    lines.append("Knowledge bases (`knowledge_bases` ids)"
                 + ("" if kb_ready else " — NOT mountable here: no ready KB gateway") + ":")
    lines += [
        f"- `{k['kb_id']}` — {k.get('name') or ''}"
        + (f" · {k['description']}" if k.get("description") else "")
        for k in (catalog.get("knowledge_bases") or [])[:CATALOG_MAX_ENTRIES]
    ] or ["- (none)"]
    if catalog.get("knowledge_bases"):
        from app.services import kb_gateway

        for kb in (catalog.get("knowledge_bases") or [])[:CATALOG_MAX_ENTRIES]:
            name = kb_gateway.retrieve_target_name(kb["kb_id"], kb.get("name") or "")
            lines.append(f"  KB `{kb['kb_id']}` runtime callable: `{name}___Retrieve`.")
        lines.append(
            "  Mounted KBs also expose `agentic-<agent-name>___AgenticRetrieveStream`; "
            "use the proposed Agent name lowercased with non-alphanumeric runs replaced "
            "by a single hyphen (trim leading/trailing hyphens; maximum 60 characters)."
        )
    lines.append("")
    if "storage" in catalog:  # the project's allowed storage (storage-mounts §8.3)
        lines.append("Storage (`storage` ids; mode `ro` unless `rw` is needed and allowed):")
        lines += [
            f"- `{e['storage_id']}` — {e.get('name') or ''} · {e.get('kind') or ''}"
            f" · max mode `{e.get('max_mode') or 'ro'}`"
            + (f" · network `{e['network_profile_id']}`" if e.get("network_profile_id") else "")
            for e in (catalog.get("storage") or [])[:CATALOG_MAX_ENTRIES]
            if e.get("status") != "blocked"
        ] or ["- (none)"]
        lines.append("")
    evaluators = catalog.get("evaluators")
    if evaluators is not None:
        lines.append("Evaluators (`evaluator_id` for `kind: existing` — prefer these; a custom "
                     "judge/code rule only for what none of them scores):")
        lines += [
            f"- `{e['evaluator_id']}` — {e.get('level', '')}"
            + (f" · {e['provider']}" if e.get("provider") else "")
            + (f" · needs {e['requires']}" if e.get("requires") else "")
            for e in evaluators[:CATALOG_MAX_ENTRIES]
        ] or ["- (none)"]
        lines.append("")
    lines.append("Memory: " + ("`disabled` or `workspace` (shared memory available)"
                              if resources.get("memory_arn") else
                              "`disabled` only (this workspace has no shared memory)"))
    if catalog.get("warnings"):
        lines.append("\nCatalog read warnings (missing results are NOT evidence of an empty "
                     "workspace):")
        lines.extend(f"- {warning}" for warning in catalog["warnings"])
    target = catalog.get("target") or {}
    if target:
        lines.append("")
        lines.append(
            f"Target: workspace `{target.get('workspace_id')}` · region "
            f"`{target.get('region')}` (account shown to the member, not to you)."
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# catalog (the only AWS reads besides the turn itself)
# ---------------------------------------------------------------------------


_SHORT_CHARS = 200
WARNING_CHARS = 2_000


def _reason(exc: BaseException) -> str:
    """Why a resource could not be read, for a catalog warning: longer than it is shown, since
    the sentence a caller reads is made of all of it (``shown_catalog``)."""
    return kept_reason(f"{type(exc).__name__}: {exc}", WARNING_CHARS)


def _short(exc: BaseException) -> str:
    return kept_reason(f"{type(exc).__name__}: {exc}", _SHORT_CHARS)


# "<what> unavailable: <why>", and for a tool what to do about it
_WARNING = re.compile(
    r"(?P<what>.*? (?:unavailable|unreadable): )(?P<why>.*?)(?P<then>; refresh the catalog .*)?",
    re.DOTALL)


def _shown_warning(warning: str, shown: Shown) -> str:
    """Its reason as any other failure of this caller. A warning of another form is all reason."""
    parts = _WARNING.fullmatch(warning)
    what, why, then = parts.groups("") if parts else ("", warning, "")
    return f"{what}{cut_reason(shown.failure(why) or '', _SHORT_CHARS)}{then}"


def _skill_files(workspace: WorkspaceContext, path: str) -> skill_paths.SkillFiles:
    files = skill_paths.parse(path, skill_paths.bucket_of(workspace))
    if files is None:
        raise ValueError(f"{path!a} is not a Skill of this workspace")
    return files


def read_skill_bytes(
    workspace: WorkspaceContext, files_of: skill_paths.SkillFiles,
) -> dict[str, bytes]:
    """Every object of one Skill, ``relative key → bytes``. Bounded by the platform skill
    bundle cap; raises ``ValueError`` when it is exceeded."""
    bucket, prefix = workspace.resources["artifacts_bucket"], files_of.prefix
    s3 = workspace.client("s3")
    files: dict[str, bytes] = {}
    total = 0
    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
    while True:
        page = s3.list_objects_v2(**kwargs)
        for obj in page.get("Contents") or []:
            key = obj["Key"]
            if key.endswith("/"):
                continue
            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
            total += len(body)
            if total > SKILL_BUNDLE_MAX_BYTES:
                raise ValueError(f"skill bundle under {prefix} exceeds the size cap")
            files[key[len(prefix):]] = body
        if not page.get("IsTruncated"):
            break
        kwargs["ContinuationToken"] = page.get("NextContinuationToken")
    return files


def bytes_digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(rel.encode())
        digest.update(b"\0")
        digest.update(files[rel])
        digest.update(b"\0")
    return digest.hexdigest()


def skill_content_snapshot(workspace: WorkspaceContext, path: str) -> dict[str, Any] | None:
    """Identity of a skill bundle's CURRENT content: its directory and the sha256 of every
    loaded object's real bytes. ``None`` when it is empty; ``AppError`` / ``ValueError``
    when ``path`` names no Skill of the workspace."""
    source = _skill_files(workspace, path)
    files = read_skill_bytes(workspace, source)
    if not files:
        return None
    return {
        "source_prefix": source.uri(workspace.resources["artifacts_bucket"]),
        "content_digest": bytes_digest(files),
        "object_count": len(files),
        "total_bytes": sum(len(b) for b in files.values()),
    }


ASSISTANT_SKILLS_PREFIX = "assistant-skills"


def skill_copy_uri(bucket: str, digest: str) -> str:
    return f"s3://{bucket}/{ASSISTANT_SKILLS_PREFIX}/{digest[:16]}/"


def publish_skill_copy(workspace: WorkspaceContext, pinned: dict[str, Any]) -> str:
    """Approved package stage only: read the reviewed source directory, prove its bytes
    still hash to the reviewed digest, and publish them as an immutable,
    content-addressed copy under the workspace's own artifacts bucket
    (``assistant-skills/<digest16>/…``, conditional writes — an existing object must
    carry the same bytes). The Harness request then loads the COPY, never the mutable
    source. Nothing is ever deleted here."""
    bucket = (workspace.resources or {}).get("artifacts_bucket")
    if not bucket:
        raise RuntimeError("workspace has no artifacts_bucket to publish the reviewed skill copy")
    source = _skill_files(workspace, pinned["source_prefix"])
    if source != _skill_files(workspace, pinned["path"]):  # what was checked is what is copied
        raise RuntimeError("the reviewed Skill and its source are not the same — refusing")
    files = read_skill_bytes(workspace, source)
    digest = bytes_digest(files) if files else None
    if not files or digest != pinned.get("content_digest"):
        raise RuntimeError(
            f"skill bytes under {pinned['source_prefix']} no longer match the reviewed content "
            f"({(digest or 'empty')[:12]} vs {str(pinned.get('content_digest'))[:12]}) — refusing "
            "to deploy changed skill bytes"
        )
    uri = skill_copy_uri(bucket, digest)
    key_prefix = uri[len(f"s3://{bucket}/"):]
    s3 = workspace.client("s3")
    for rel, body in sorted(files.items()):
        key = key_prefix + rel
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*")
        except ClientError as exc:
            code = (exc.response or {}).get("Error", {}).get("Code")
            if code not in ("PreconditionFailed", "412"):
                raise
            existing = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
            if existing != body:  # same digest can never carry different bytes
                raise RuntimeError(
                    f"immutable skill copy {key} exists with different bytes — refusing to deploy"
                ) from exc
    return uri


def verify_skill_copy(workspace: WorkspaceContext, copy_uri: str, pinned: dict[str, Any]) -> None:
    files = read_skill_bytes(workspace, _skill_files(workspace, copy_uri))
    if not files or bytes_digest(files) != pinned.get("content_digest"):
        raise RuntimeError(f"immutable skill copy {copy_uri} does not match the reviewed digest")


def owner_viewer(db: Session, workspace_id: str, principal: str | None) -> Viewer:
    """Whose eyes a conversation's catalog is read with: its OWNER's, so a
    collaborator refreshing a shared conversation still gets the owner's view
    (workspace isolation, `services/visibility.py`)."""
    return visibility.viewer_for_principal(db, db.get(Workspace, workspace_id), principal)


def restrict_catalog(
    db: Session, workspace_id: str, viewer: Viewer, catalog: dict[str, Any]
) -> dict[str, Any]:
    """The catalog as ``viewer`` (the conversation owner) may see it: the KBs
    workspace isolation hides are dropped, and so are another project's (AWS lists
    every project's KBs — design §5.5), so an approval can never pin one. Another
    project's registered Skills are dropped by the rule of the Registry's own list. Custom
    evaluators are never in the catalog. The storage a proposal may mount is the
    current project's allowed set (storage-mounts §8.3), read from the database on
    every call. The deploy-job re-validation reads the unrestricted catalog."""
    storage = proposal_contract.storage_catalog(db, workspace_id, current_project())
    if storage or "storage" in catalog:
        catalog = {**catalog, "storage": storage}
    foreign = skill_paths.foreign_record_ids(db, workspace_id, current_project())
    if foreign and catalog.get("skills"):
        catalog = {**catalog, "skills": [
            s for s in catalog["skills"] if s.get("record_id") not in foreign]}
    if not catalog.get("knowledge_bases") or (not viewer.filters and current_project() is None):
        return catalog
    from app.routers.knowledge import visible_kbs

    return {**catalog,
            "knowledge_bases": visible_kbs(db, workspace_id, viewer,
                                           list(catalog["knowledge_bases"]))}


def owner_catalog(
    db: Session | None, conversation: AssistantConversation, reader: Reader = Reader.NOBODY,
) -> dict[str, Any]:
    """The conversation's stored catalog snapshot as its owner may see it NOW.

    The snapshot is taken at create / refresh; a workspace switched to isolated
    afterwards must not keep showing (or prompting with) KBs the owner can no
    longer see; the project's storage entries are re-read too (storage-mounts §8.3).
    For the page and the model: a user name and password in an MCP server's address is
    hidden. A proposal is resolved against the stored catalog, which has it. ``reader``: the
    caller; the model is nobody, since it repeats a warning to whoever asks."""
    catalog = conversation.catalog or {}
    if db is None:
        return shown_catalog(catalog, reader)
    return shown_catalog(restrict_catalog(
        db, conversation.workspace_id,
        owner_viewer(db, conversation.workspace_id, conversation.owner_principal), catalog,
    ), reader)


def shown_catalog(catalog: dict[str, Any], reader: Reader = Reader.NOBODY) -> dict[str, Any]:
    """``catalog`` with the user names and passwords in addresses hidden, also in a warning
    that quotes one, and with as much of a warning's reason as ``reader`` reads of a failure."""
    tools = [tool for tool in catalog.get("tools") or [] if isinstance(tool, dict)]
    known = [tool["url"] for tool in tools if isinstance(tool.get("url"), str)]
    shown = url_credentials.mask_value(catalog, known)
    for tool, hidden in zip(tools, shown.get("tools") or [], strict=False):
        if "description" in tool:
            hidden["description"] = registry_console.shown_description(tool["description"])
    if shown.get("warnings"):
        caller = reader.of(None)
        shown["warnings"] = [_shown_warning(str(w), caller) for w in shown["warnings"]]
    return shown


def fetch_catalog(workspace: WorkspaceContext) -> dict[str, Any]:
    """Existing, attachable resources of the workspace with their deployment identity.

    Same sources as the create wizard (APPROVED registry MCP + AGENT_SKILLS records,
    ACTIVE managed KBs) plus what an approval pins: the live gateway ARN and
    outbound-auth identity per gateway record, the S3 content digest per skill, and
    the workspace prerequisites (shared memory ARN, KB gateway + OAuth provider,
    execution role). A failing source degrades to an empty list plus a warning.
    Unrestricted: callers acting for a conversation owner apply ``restrict_catalog``.
    """
    warnings: list[str] = []
    from app.assistant.tool_catalog import enrich_tool
    from app.harness_tool_access import NATIVE_HARNESS_TOOLS

    tools: list[dict[str, Any]] = []
    skills: list[dict[str, Any]] = []
    kbs: list[dict[str, Any]] = []
    try:
        records = registry_console.attachable_records(workspace)
        gateway_refs: list[ToolRef] = []
        for server in records.get("mcp_servers") or []:
            if server.get("gateway"):
                if not (server.get("record_id") and server.get("gateway_id")):
                    continue
                entry = {
                    "key": f"gateway:{server['name']}",
                    "kind": "gateway",
                    "name": server["name"],
                    "description": server.get("description") or "",
                    "record_id": server["record_id"],
                    "gateway_id": server["gateway_id"],
                    "gateway_arn": server.get("gateway_arn"),
                    "gateway_name": None,
                    "auth_type": server.get("auth_type"),
                    "outbound_auth": None,
                    "attachable": bool(server.get("attachable", True)),
                    "reason": server.get("attachability_reason"),
                    "runtime_tools": server.get("runtime_tools"),
                }
                tools.append(entry)
                if entry["attachable"]:
                    gateway_refs.append(ToolRef(
                        type="gateway", name=server["name"],
                        config={"record_id": server["record_id"],
                                "gateway_id": server["gateway_id"]},
                    ))
            elif server.get("url"):
                tools.append({
                    "key": f"mcp:{server['name']}",
                    "kind": "mcp",
                    "name": server["name"],
                    "description": server.get("description") or "",
                    "url": server["url"],
                    "record_id": server.get("record_id"),
                    "attachable": bool(server.get("attachable", True)),
                    "reason": server.get("attachability_reason"),
                })
        if gateway_refs:
            # The live gateway identity (ARN + outbound-auth identity) the deployer
            # will attach — resolved with the same helper the deploy stage uses.
            try:
                by_arn = {
                    a["gateway_arn"]: a
                    for a in registry_console.resolve_gateway_attachments(gateway_refs, workspace)
                }
                by_id = {a.get("gateway_id"): a for a in by_arn.values()}
                for entry in tools:
                    if entry["kind"] != "gateway":
                        continue
                    att = by_id.get(entry["gateway_id"])
                    if att is None:
                        entry["attachable"] = False
                        entry["reason"] = entry["reason"] or "gateway could not be resolved"
                        continue
                    entry["gateway_arn"] = att.get("gateway_arn")
                    entry["gateway_name"] = att.get("gateway_name")
                    entry["auth_type"] = att.get("auth_type")
                    entry["outbound_auth"] = att.get("outbound_auth")
            except (AppError, ClientError, KeyError, ValueError) as exc:
                warnings.append(f"gateway resolution unavailable: {_reason(exc)}")
                for entry in tools:
                    if entry["kind"] == "gateway":
                        entry["attachable"] = False
                        entry["reason"] = "gateway could not be resolved"
        for entry in tools:
            enrich_tool(entry, warnings)
        for skill in records.get("skills") or []:
            if not skill.get("path"):
                continue
            snapshot = None
            try:
                snapshot = skill_content_snapshot(workspace, skill["path"])
            except (AppError, ClientError, KeyError, ValueError) as exc:
                warnings.append(f"skill '{skill['name']}' content unreadable: {_reason(exc)}")
            skills.append({
                "key": skill["name"],
                "name": skill["name"],
                "description": skill.get("description") or "",
                "path": skill["path"],
                "record_id": skill.get("record_id"),
                "source_prefix": (snapshot or {}).get("source_prefix"),
                "content_digest": (snapshot or {}).get("content_digest"),
                "object_count": (snapshot or {}).get("object_count"),
                "total_bytes": (snapshot or {}).get("total_bytes"),
            })
    except (AppError, ClientError, KeyError, ValueError) as exc:
        warnings.append(f"registry catalog unavailable: {_reason(exc)}")
    try:
        for item in knowledge.list_kbs(workspace):
            if item.get("status") == "ACTIVE" and item.get("kb_id"):
                kbs.append({
                    "kb_id": item["kb_id"],
                    "name": item.get("name") or "",
                    "description": item.get("description") or "",
                })
    except (AppError, ClientError, KeyError, ValueError) as exc:
        warnings.append(f"knowledge base catalog unavailable: {_reason(exc)}")
    res = _agent_resources(workspace)
    kb_gateway: dict[str, Any] | None = None
    if res.get("kb_gateway_id"):
        try:  # the live configuration a KB mount would depend on (read-only)
            detail = control_client(workspace).get_gateway(gatewayIdentifier=res["kb_gateway_id"])
            kb_gateway = gateway_identity(detail)
        except Exception as exc:  # unreadable → not mountable here (never created)
            warnings.append(f"knowledge-base gateway unreadable: {_reason(exc)}")
    evaluators = catalog_evaluators(workspace, warnings)
    return {
        "fetched_at": datetime.now(UTC).isoformat(),
        "runtime_builtin_tools": list(NATIVE_HARNESS_TOOLS),
        "tools": tools,
        "skills": skills,
        "knowledge_bases": kbs,
        "evaluators": evaluators,
        "warnings": warnings,
        "resources": {
            "memory_arn": res.get("memory_arn"),
            "kb_gateway_id": res.get("kb_gateway_id"),
            "kb_gateway_arn": res.get("kb_gateway_arn"),
            "oauth_provider_arn": res.get("oauth_provider_arn"),
            "execution_role_arn": res.get("execution_role_arn"),
            "kb_gateway": kb_gateway,
            # an isolated project's own scopes (§10.6); absent → the workspace scope
            **({"gateway_scopes": list(res["gateway_scopes"])}
               if res.get("gateway_scopes") else {}),
        },
        "target": {
            "workspace_id": workspace.id,
            "account_id": workspace.account_id,
            "region": workspace.region,
        },
    }


def _agent_resources(workspace: WorkspaceContext) -> dict[str, Any]:
    """The resource map as an agent of the current project sees it: an isolated,
    provisioned project's gateway provider / scopes (§10.6) and default memory
    (§10.4); the workspace map itself for every other project."""
    from app.services import project_gateway, project_memory

    res = project_gateway.effective_resources(
        dict(workspace.resources or {}), current_project(), workspace.id)
    return project_memory.memory_resources(res, workspace.id)


def catalog_evaluators(workspace: WorkspaceContext, warnings: list[str]) -> list[dict[str, Any]]:
    """The ready-made evaluators a proposal may reference as ``kind: existing``: the
    AWS built-ins (the static list) plus the account's third-party evaluators (one
    read-only ``ListEvaluators``). Custom evaluators are deliberately absent: the
    architect proposes new judges/rules explicitly, it never adopts another agent's.
    The same listing drops a documented built-in this region does not offer yet (as
    the console catalog does); a listing that names no built-ins hides none. A failing
    listing degrades to the full built-in list plus a warning."""
    listed: list[dict[str, Any]] = []
    try:
        listed = ac.list_evaluators(control_client(workspace))
    except Exception as exc:  # the built-ins still stand
        warnings.append(f"third-party evaluator listing unavailable: {_reason(exc)}")
    ids = [str(ev.get("evaluatorId") or "") for ev in listed]
    offered = {eid for eid in ids if eid.startswith("Builtin.")}
    out = [
        {"evaluator_id": eid, "level": level, "source": "builtin"}
        for eid, level in ac.ALL_BUILTIN_EVALUATORS.items()
        if not offered or eid in offered
    ] + [
        {"evaluator_id": eid, "level": level, "source": "builtin",
         "requires": "expected_trajectory"}
        for eid, level in ac.TRAJECTORY_EVALUATORS.items()
        if not offered or eid in offered
    ]
    for eid, ev in zip(ids, listed, strict=True):
        if not eid.startswith("ThirdParty.") or ev.get("status") not in (None, "ACTIVE"):
            continue
        out.append({"evaluator_id": eid, "level": ev.get("level") or "TRACE",
                    "source": "third_party", "provider": ev.get("provider") or ""})
    return out[:CATALOG_MAX_ENTRIES]


# ---------------------------------------------------------------------------
# availability
# ---------------------------------------------------------------------------

REASON_PRESET = "preset_not_active"


def preset_agent(db: Session, workspace_id: str) -> Agent | None:
    agent = system_agents.find_installed(db, workspace_id, PRESET)
    return agent if agent is not None and agent.status == "active" and agent.arn else None


def deploy_requirements(row: Workspace) -> list[dict[str, str]]:
    missing: list[dict[str, str]] = []
    if row.bootstrap_status != "ready":
        missing.append({"code": system_agents.REQ_BOOTSTRAP,
                        "message": f"workspace bootstrap is '{row.bootstrap_status}'"})
    if not (row.resources or {}).get("execution_role_arn"):
        missing.append({"code": system_agents.REQ_ROLE,
                        "message": "execution_role_arn missing from the workspace resource map"})
    return missing


def availability(db: Session, row: Workspace, identity: Identity) -> dict[str, Any]:
    preset = system_agents.preset_status(db, row, PRESET, is_admin=identity.is_admin)
    can_deploy = project_can(db, identity, row.id, PERMISSION_DEPLOY)  # the project's keys
    agent = preset_agent(db, row.id)
    res = row.resources or {}
    return {
        "workspace_id": row.id,
        "account_id": row.account_id,
        "region": row.region,
        "available": agent is not None,
        "reasons": [] if agent is not None else [REASON_PRESET],
        "preset": {
            "key": preset["key"],
            "label": preset["label"],
            "status": preset["status"],
            "agent_id": preset["agent_id"],
            "requirements": preset["requirements"],
            "can_install": preset["can_install"],
        },
        "can_deploy": can_deploy,
        "deploy_requirements": deploy_requirements(row),
        "capabilities": {
            "shared_memory": bool(res.get("memory_arn")),
            "kb_gateway": bool(res.get("kb_gateway_id") and res.get("oauth_provider_arn")),
        },
        "is_admin": identity.is_admin,
        # SE-047: materializing an evaluation plan (AWS evaluators + Lambda + IAM)
        # needs the deploy permission; every member prepares/edits plans
        "can_materialize_evaluation_assets": can_deploy,
        # assistant-context C3: what one turn may replay with the preset's model
        "replay_budget": replay_budget(db, row.id).as_dict(),
        "owner": identity.username,
        "principal": principal_of(identity),
    }


def _require_available(db: Session, row: Workspace) -> Agent:
    agent = preset_agent(db, row.id)
    if agent is None:
        status = system_agents.preset_status(db, row, PRESET, is_admin=False)
        raise AppError(
            "assistant.unavailable",
            f"the {PRESET.label} preset is not active in this workspace "
            f"(status: {status['status']}); an administrator installs it from the "
            "System presets panel",
            {"preset_status": status["status"], "requirements": status["requirements"]},
            status_code=409,
        )
    return agent


# ---------------------------------------------------------------------------
# conversations
# ---------------------------------------------------------------------------


def owned_conversation(
    db: Session, workspace_id: str, principal: str, conversation_id: str
) -> AssistantConversation:
    """Principal + workspace bound; anything else — including a legacy row with no
    principal — is indistinguishable from missing."""
    row = db.get(AssistantConversation, conversation_id)
    if (
        row is None
        or row.workspace_id != workspace_id
        or row.owner_principal is None
        or row.owner_principal != principal
    ):
        raise NotFoundError("assistant.conversation_not_found", "conversation not found")
    return row


def accessible_conversation(
    db: Session, workspace_id: str, principal: str, conversation_id: str
) -> AssistantConversation:
    """The owner's conversation, or one an admin shared with the project — every
    route but delete (and its footprint) resolves through this. A conversation whose
    CLEAR is queued or running refuses every write (409): a turn, approval or new asset
    started now would race the teardown (``assistant.purge``)."""
    row = db.get(AssistantConversation, conversation_id)
    if row is None or row.workspace_id != workspace_id or not may_collaborate(row, principal):
        raise NotFoundError("assistant.conversation_not_found", "conversation not found")
    if row.purge_job_id:
        job = db.get(Job, row.purge_job_id)
        if job is not None and job.status in ("queued", "running"):
            raise AppError(
                "assistant.conversation_clearing",
                "this conversation is being cleared — wait for the clear to finish",
                {"job_id": job.id}, status_code=409,
            )
    return row


def viewable_conversation(
    db: Session, workspace_id: str, identity: Identity, conversation_id: str
) -> AssistantConversation:
    """``accessible_conversation`` widened for reads: an administrator also resolves
    any other member's conversation of the project (read-only). Only the read
    routes — detail, evaluation plan, operation status — and sharing use this."""
    row = db.get(AssistantConversation, conversation_id)
    if (
        row is None
        or row.workspace_id != workspace_id
        or not may_view(row, principal_of(identity), is_admin=identity.is_admin)
    ):
        raise NotFoundError("assistant.conversation_not_found", "conversation not found")
    return row


LIST_LIMIT = 50
ADMIN_LIST_LIMIT = 200  # an administrator lists every member's conversations


def list_conversations(db: Session, workspace_id: str, identity: Identity) -> list[dict[str, Any]]:
    """The caller's own conversations plus the ones shared with the project; for an
    administrator, every member's in the selected project."""
    principal = principal_of(identity)
    rows = (
        db.query(AssistantConversation)
        .filter(
            AssistantConversation.workspace_id == workspace_id,
            viewer_clause(principal, is_admin=identity.is_admin),
        )
        .order_by(AssistantConversation.updated_at.desc())
        .limit(ADMIN_LIST_LIMIT if identity.is_admin else LIST_LIMIT)
        .all()
    )
    trimmed = context_trimmed(db, [r.id for r in rows], workspace_id)
    return [{**conversation_summary(db, r, viewer=principal), "context_trimmed": r.id in trimmed}
            for r in rows]


def set_shared(
    db: Session, workspace_id: str, identity: Identity, conversation_id: str, shared: bool
) -> AssistantConversation:
    """Publish/unpublish a conversation to every member of its project — by its owner, or
    by an administrator, who reads every conversation and so may share any of them
    (sharing is how an admin turns a read-only one into a collaboration); a
    collaborator on a shared one cannot toggle it."""
    principal = principal_of(identity)
    row = viewable_conversation(db, workspace_id, identity, conversation_id)
    if not identity.is_admin and row.owner_principal != principal:
        raise AppError(
            "assistant.share_forbidden",
            "only the conversation's owner or an administrator can change its sharing",
            status_code=403,
        )
    if row.shared != shared:
        # Direct UPDATE: a share is not conversation activity, so it must not bump
        # ``updated_at`` (the history order) the way an ORM flush would.
        db.execute(
            update(AssistantConversation)
            .where(AssistantConversation.id == row.id)
            .values(
                shared=shared,
                shared_by=identity.username if shared else None,
                shared_at=datetime.now(UTC) if shared else None,
                updated_at=row.updated_at,
            )
        )
        db.commit()
        db.refresh(row)
    return row


def create_conversation(
    db: Session, row: Workspace, workspace: WorkspaceContext, identity: Identity, title: str
) -> AssistantConversation:
    agent = _require_available(db, row)
    catalog = restrict_catalog(
        db, row.id, visibility.viewer_for_principal(db, row, principal_of(identity)),
        fetch_catalog(workspace),
    )
    conversation = AssistantConversation(
        workspace_id=row.id,
        owner=identity.username,
        owner_principal=principal_of(identity),
        preset_agent_id=agent.id,
        title=(title or "")[:200],
        catalog=catalog,
    )
    db.add(conversation)
    db.commit()
    return conversation


def refresh_catalog(
    db: Session, conversation: AssistantConversation, workspace: WorkspaceContext
) -> dict[str, Any]:
    preparation.require_idle(conversation)
    cid, principal = conversation.id, conversation.owner_principal
    expected = (conversation.preparation or {}).get("revision", 0)
    catalog = restrict_catalog(
        db, conversation.workspace_id, owner_viewer(db, conversation.workspace_id, principal),
        preparation.live_catalog(workspace, list(conversation.preparation_sources or [])),
    )
    _lock_conversation(db, cid)
    try:
        conversation = owned_conversation(db, workspace.id, principal, cid)
        preparation.require_idle(conversation)
        preparation.check_revision(conversation, expected)
        conversation.preparation = {**(conversation.preparation or {}),
                                    "revision": expected + 1}
        conversation.catalog = catalog
        preparation.revise_latest(db, conversation, conversation.owner)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return catalog


def _messages(db: Session, conversation_id: str) -> list[AssistantMessage]:
    return (
        db.query(AssistantMessage)
        .filter(AssistantMessage.conversation_id == conversation_id)
        .order_by(AssistantMessage.id.asc())
        .all()
    )


def _proposals(db: Session, conversation_id: str) -> list[AssistantProposal]:
    return (
        db.query(AssistantProposal)
        .filter(AssistantProposal.conversation_id == conversation_id)
        .order_by(AssistantProposal.revision.asc())
        .all()
    )


def latest_proposal(db: Session, conversation_id: str) -> AssistantProposal | None:
    return (
        db.query(AssistantProposal)
        .filter(AssistantProposal.conversation_id == conversation_id)
        .order_by(AssistantProposal.revision.desc())
        .first()
    )


def proposal_by_revision(
    db: Session, conversation_id: str, revision: int
) -> AssistantProposal | None:
    return (
        db.query(AssistantProposal)
        .filter(AssistantProposal.conversation_id == conversation_id,
                AssistantProposal.revision == revision)
        .first()
    )


def conversation_summary(
    db: Session, row: AssistantConversation, viewer: str | None = None
) -> dict[str, Any]:
    """``viewer`` is the reading principal; omitted, ``mine`` reports true — the
    routes that omit it answer the caller about its own action's result."""
    proposal = latest_proposal(db, row.id)
    return {
        "id": row.id,
        "title": row.title,
        "owner": row.owner,
        "mine": viewer is None or row.owner_principal == viewer,
        # an administrator viewing another member's unshared conversation
        "read_only": viewer is not None and not may_collaborate(row, viewer),
        "shared": bool(row.shared),
        "shared_by": row.shared_by,
        "shared_at": row.shared_at.isoformat() if row.shared_at else None,
        "turns": row.turns,
        "turn_in_progress": row.active_turn,
        "status": row.status,
        "proposal_status": proposal.status if proposal else None,
        "proposal_revision": proposal.revision if proposal else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def conversation_detail(
    db: Session, row: AssistantConversation, viewer: str | None = None,
    reader: Reader = Reader.NOBODY,
) -> dict[str, Any]:
    """``reader``: how much of a failure the caller reads (``services/spec_view``)."""
    return {
        **conversation_summary(db, row, viewer),
        "catalog": owner_catalog(db, row, reader),
        "preparation": preparation.view(db, row),
        "messages": [
            {
                "id": m.id,
                "turn": m.turn,
                "role": m.role,
                "text": whole_reason(m.text) if m.role == "error" and m.text else m.text,
                "name": m.name,
                # rows from before authors were recorded were always the owner's
                "author": (m.author or row.owner) if m.role == "user" else None,
                "at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in _messages(db, row.id)
            if m.role != SESSION_ROLE
        ],
        "proposals": [proposal_out(db, p, reader) for p in _proposals(db, row.id)],
        "context": context_window(db, row),
        "context_digest": digest.view(row),
    }


def proposal_out(
    db: Session, p: AssistantProposal, reader: Reader = Reader.NOBODY
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": p.id,
        "conversation_id": p.conversation_id,
        "revision": p.revision,
        "source": p.source,
        "status": p.status,
        "content": p.content,
        "content_hash": p.content_hash,
        "bindings": url_credentials.mask_value(proposal_contract.bindings_view(p.bindings)),
        "validation_errors": p.validation_errors or [],
        "created_by": p.created_by,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "approval": None,
        "rejected_by": p.rejected_by,
        "rejected_at": p.rejected_at.isoformat() if p.rejected_at else None,
    }
    if p.status == "approved":
        out["approval"] = _approval_out(db, p, reader)
    return out


def _approval_out(
    db: Session, p: AssistantProposal, reader: Reader = Reader.NOBODY
) -> dict[str, Any]:
    agent = db.get(Agent, p.agent_id) if p.agent_id else None
    shown = reader.of(agent)
    job = db.get(Job, p.job_id) if p.job_id else None
    return {
        "approved_by": p.approved_by,
        "approved_at": p.approved_at.isoformat() if p.approved_at else None,
        "agent_id": p.agent_id,
        "agent_name": agent.name if agent else None,
        "agent_status": agent.status if agent else None,
        "agent_error": shown.failure(agent.error) if agent else None,
        "details_hidden": shown.details_hidden,
        "deployment_id": p.deployment_id,
        "job_id": p.job_id,
        "job_status": job.status if job else None,
    }


# ---------------------------------------------------------------------------
# the conversation write lock + turn claim
# ---------------------------------------------------------------------------


def _lock_conversation(db: Session, conversation_id: str) -> None:
    """Take the SQLite write lock on the conversation row as the FIRST statement
    of a transaction. Concurrent writers block until this transaction ends and
    then re-read current state; nothing here reads before it writes, so a shared
    → reserved upgrade can never deadlock. Callers keep the transaction short and
    never do network I/O while holding it."""
    db.rollback()  # start clean: no stale shared lock from an earlier read
    db.expire_all()
    rows = db.execute(
        update(AssistantConversation)
        .where(AssistantConversation.id == conversation_id)
        .values(updated_at=datetime.now(UTC))
    ).rowcount
    if rows != 1:
        db.rollback()
        raise NotFoundError("assistant.conversation_not_found", "conversation not found")


def _turn_limit_error() -> AppError:
    return AppError(
        "assistant.conversation_full",
        f"this conversation reached {MAX_TURNS} turns; start a new one",
        {"max_turns": MAX_TURNS}, status_code=409,
    )


def _turn_claim_ttl(db: Session | None, row: AssistantConversation) -> int:
    """The claim TTL for this conversation's turns, from the turn budget its preset
    agent runs with (the agent of its latest turn, else the workspace's installed
    preset). ``TURN_CLAIM_TTL_S`` when neither — nor its stored budget — is readable."""
    if db is None:
        return TURN_CLAIM_TTL_S
    agent = db.get(Agent, row.preset_agent_id) if row.preset_agent_id else None
    if agent is None and row.workspace_id:
        agent = system_agents.find_installed(db, row.workspace_id, PRESET)
    budget = (agent.spec or {}).get("timeout_seconds") if agent is not None else None
    if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
        return TURN_CLAIM_TTL_S
    return claim_ttl_s(min(budget, MAX_TURN_TIMEOUT_S))


def _claim_is_stale(row: AssistantConversation, now: datetime,
                    db: Session | None = None) -> bool:
    if row.active_turn is None or row.active_turn_started_at is None:
        return False
    started = row.active_turn_started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    ttl = _turn_claim_ttl(db if db is not None else object_session(row), row)
    return now - started > timedelta(seconds=ttl)


# Single-host live ownership: turns streaming in THIS process. A claim whose owner is
# still alive here is never taken over, whatever its age; TTL takeover is for orphans
# of a dead process only. The durable token still fences every write.
_LIVE_TURNS: dict[str, str] = {}
_LIVE_TURNS_LOCK = threading.Lock()


def _turn_live_here(conversation_id: str) -> bool:
    with _LIVE_TURNS_LOCK:
        return conversation_id in _LIVE_TURNS


def claim_turn(db: Session, conversation_id: str) -> tuple[int, str]:
    """Atomically reserve the next turn number, refusing while another turn is in
    flight (`409 assistant.turn_in_progress`) or the conversation is full. A claim
    older than its TTL (``claim_ttl_s`` of the preset's turn budget) is taken over;
    the previous holder's token is invalidated so it can never publish (fail-safe, no
    result stealing)."""
    now = datetime.now(UTC)
    token = uuid.uuid4().hex
    # ONE ownership acquisition: the process-level registry lock is held across the
    # durable claim AND its local publication, so no other claimer in this process
    # can observe "claimed but not yet live" and take the turn over as an orphan.
    with _LIVE_TURNS_LOCK:
        return _claim_turn_locked(db, conversation_id, now, token)


def _claim_turn_locked(
    db: Session, conversation_id: str, now: datetime, token: str
) -> tuple[int, str]:
    _lock_conversation(db, conversation_id)
    preparation.require_no_import(db.get(AssistantConversation, conversation_id))
    claimed = db.execute(
        update(AssistantConversation)
        .where(
            AssistantConversation.id == conversation_id,
            AssistantConversation.active_turn.is_(None),
            AssistantConversation.turns < MAX_TURNS,
        )
        .values(turns=AssistantConversation.turns + 1,
                active_turn=AssistantConversation.turns + 1,
                active_turn_started_at=now, active_turn_token=token)
    ).rowcount
    if claimed != 1:
        row = db.get(AssistantConversation, conversation_id)
        if (row is not None and _claim_is_stale(row, now, db) and row.turns < MAX_TURNS
                and conversation_id not in _LIVE_TURNS):  # registry lock is held
            claimed = db.execute(
                update(AssistantConversation)
                .where(AssistantConversation.id == conversation_id,
                       AssistantConversation.active_turn == row.active_turn,
                       AssistantConversation.active_turn_token == row.active_turn_token)
                .values(turns=AssistantConversation.turns + 1,
                        active_turn=AssistantConversation.turns + 1,
                        active_turn_started_at=now, active_turn_token=token)
            ).rowcount
        if claimed != 1:
            db.rollback()
            if row is None:
                raise NotFoundError("assistant.conversation_not_found", "conversation not found")
            if row.turns >= MAX_TURNS and row.active_turn is None:
                raise _turn_limit_error()
            # another request held the claim when ours ran (it may have finished
            # since — a lost race is still "someone else's turn", never a fabricated one)
            raise AppError(
                "assistant.turn_in_progress",
                "another turn of this conversation was in flight; send the message again",
                {"active_turn": row.active_turn}, status_code=409,
            )
    db.commit()
    _LIVE_TURNS[conversation_id] = token  # published before any other claimer may run
    db.expire_all()
    turn = db.execute(
        select(AssistantConversation.active_turn)
        .where(AssistantConversation.id == conversation_id)
    ).scalar_one()
    return turn, token


def _holds_claim(db: Session, conversation_id: str, turn: int, token: str) -> bool:
    row = db.execute(
        select(AssistantConversation.active_turn, AssistantConversation.active_turn_token)
        .where(AssistantConversation.id == conversation_id)
    ).first()
    return row is not None and row[0] == turn and row[1] == token


def release_turn(db: Session, conversation_id: str, turn: int, token: str) -> None:
    db.rollback()
    db.execute(
        update(AssistantConversation)
        .where(AssistantConversation.id == conversation_id,
               AssistantConversation.active_turn == turn,
               AssistantConversation.active_turn_token == token)
        .values(active_turn=None, active_turn_started_at=None, active_turn_token=None,
                updated_at=datetime.now(UTC))
    )
    db.commit()


def clear_stale_turn_claims() -> int:
    """Startup: a claim can only be held by a live request of THIS process, so every
    claim found at boot belongs to a process that died mid-turn."""
    db = SessionLocal()
    try:
        count = db.execute(
            update(AssistantConversation)
            .where(AssistantConversation.active_turn.isnot(None))
            .values(active_turn=None, active_turn_started_at=None, active_turn_token=None)
        ).rowcount
        db.execute(update(AssistantConversation)
                   .where(AssistantConversation.preparation_token.isnot(None))
                   .values(preparation_token=None))
        db.commit()
        return count
    finally:
        db.close()


def require_turn_capacity(conversation: AssistantConversation) -> None:
    """409 before a stream opens (a refusal inside the stream would be a 500)."""
    preparation.require_no_import(conversation)
    if (conversation.turns or 0) + 1 > MAX_TURNS:
        raise _turn_limit_error()
    if conversation.active_turn is not None and (
        _turn_live_here(conversation.id) or not _claim_is_stale(conversation, datetime.now(UTC))
    ):
        raise AppError(
            "assistant.turn_in_progress",
            f"turn {conversation.active_turn} of this conversation is still streaming; wait "
            "for it to finish",
            {"active_turn": conversation.active_turn}, status_code=409,
        )


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


def patch_base(db: Session, conversation_id: str) -> AssistantProposal | None:
    """The revision a ``launchpad-proposal-patch`` applies to: the newest one whose
    stored content is a real proposal object (an oversized / unparseable block leaves
    only a marker, so the revision before it stays the base). Any status: an invalid
    revision is corrected in place, an approved one is iterated after deployment."""
    for row in reversed(_proposals(db, conversation_id)):
        if proposal_contract.is_patch_base(row.content):
            return row
    return None


def current_proposal_section(base: AssistantProposal | None, *, inline: bool = False) -> str:
    """The exact stored JSON the next revision is written against. Replayed replies
    carry no proposal blocks (``compose_messages``), so this is the model's single view
    of the proposal, and the operations it writes address exactly these members."""
    if base is None:
        return ""
    payload = json.dumps(base.content, ensure_ascii=False, separators=(",", ":"))
    errors = ""
    if base.status == "invalid" and base.validation_errors:
        errors = ("\nIt does not validate yet — the errors to fix:\n"
                  + _error_lines(list(base.validation_errors)) + "\n")
    example = (f'{{"base_revision": {base.revision}, "operations": [{{"op": "replace", '
               '"path": "/system_prompt", "value": "…"}]}')
    if inline:
        how = (f'call `{submission.TOOL_NAME}` with `{{"change": {example}}}` instead of '
               "submitting the whole proposal again")
        full = "Submit a complete `proposal` only when the change rewrites most of it."
    else:
        how = (f"append ONE fenced `{proposal_contract.PATCH_FENCE}` block instead of a full "
               f"proposal: `{example}`")
        full = (f"Emit a full `{proposal_contract.PROPOSAL_FENCE}` block only when the change "
                "rewrites most of the proposal.")
    return f"""

## Current stored proposal — revision {base.revision} ({base.status})

This is the exact JSON Launchpad stored for the latest proposal (defaults filled in,
member edits and resource selections applied).{errors}
To change it — a correction, a member's request, an optimization round — {how}.
Operations are RFC 6902 `add` / `remove` / `replace` / `test` with JSON Pointer paths
into THIS JSON (array indexes as stored; `-` appends to an array; `~1` escapes `/`).
They apply in order, all or none, and the result is validated like a full proposal.
{full} The member does not see the JSON: in the conversation describe what changed in
plain words, and never mention patches, operations, JSON Pointer or revision mechanics.

```json
{payload}
```
"""


def submit_tool_section() -> str:
    return f"""

## Submitting the proposal: the `{submission.TOOL_NAME}` tool

This conversation offers the `{submission.TOOL_NAME}` tool. It REPLACES the fenced
`{proposal_contract.PROPOSAL_FENCE}` / `{proposal_contract.PATCH_FENCE}` blocks described
above: the members and every rule stay the same, only the delivery changes. Never print
proposal JSON in the reply.
- A first proposal: call it with `{{"proposal": {{…the complete object…}}}}`.
- A later revision: call it with `{{"change": {{"base_revision": N, "operations": […]}}}}`
  against the current stored proposal below.
- It answers with Launchpad's own validation: `accepted`, or `rejected` with the
  errors. On `rejected`, fix exactly those errors with a `change` whose `base_revision`
  is the `candidate_revision` the result names, and call it again BEFORE ending the
  reply — the member should receive a proposal that validates. Walk the skill's
  self-check before the first call; each rejected call costs the member time.
- When the reply ends, the last submission becomes the member's reviewable proposal.
  Keep the design explanation in the reply text as usual. Do not mention the tool, its
  results, patches or operations to the member.
"""


def _base_of(conversation: AssistantConversation) -> AssistantProposal | None:
    db = object_session(conversation)
    return patch_base(db, conversation.id) if db is not None else None


def protocol_preamble() -> str:
    """``PROTOCOL_PREAMBLE`` announcing the configured proposal default model
    (settings.assistant_model_id) instead of the built-in one."""
    configured = proposal_contract.proposal_default_model_id()
    builtin = proposal_contract.PROPOSAL_DEFAULT_MODEL_ID
    if configured == builtin:
        return PROTOCOL_PREAMBLE
    return PROTOCOL_PREAMBLE.replace(
        f"`{builtin}` / `\"bedrock\"`", f"`{configured}` / `\"bedrock\"`")


def _preamble(conversation: AssistantConversation, *, inline: bool = False) -> str:
    return (protocol_preamble() + "\n"
            + catalog_section(owner_catalog(object_session(conversation), conversation))
            + preparation.context(conversation)
            + digest.preamble_section(conversation)
            + (submit_tool_section() if inline else "")
            + current_proposal_section(_base_of(conversation), inline=inline))


_REPLAY_PROPOSAL_RE = re.compile(
    r"```(?:" + re.escape(proposal_contract.PROPOSAL_FENCE) + r"|"
    + re.escape(proposal_contract.PATCH_FENCE) + r")[ \t]*\r?\n.*?\r?\n[ \t]*```",
    re.DOTALL,
)
REPLAY_PROPOSAL_MARKER = (
    "[proposal block of this reply omitted from the replay — its stored result is part "
    "of the current stored proposal in the protocol preamble]"
)


def _strip_proposal_blocks(text: str) -> str:
    return _REPLAY_PROPOSAL_RE.sub(REPLAY_PROPOSAL_MARKER, text)


# ---------------------------------------------------------------------------
# the replay budget (assistant-context C3)
# ---------------------------------------------------------------------------

# CJK ideographs, kana, hangul, their punctuation and full-width forms: about one token
# each; everything else is estimated at four characters per token (conservative).
_CJK_RE = re.compile(
    "[\u2e80-\u303f\u3040-\u30ff\u3100-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
    "\ua960-\ua97f\uac00-\ud7ff\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef"
    "\U00020000-\U0003134f]"
)


def estimate_tokens(text: str) -> int:
    """Estimated model tokens of ``text``: 1 per CJK character, 1 per 4 others."""
    if not text:
        return 0
    other = len(_CJK_RE.sub("", text))
    return (len(text) - other) + -(-other // 4)


def _longest_key(table: dict[str, Any], model_id: str) -> Any:
    """The entry whose key is the longest substring of ``model_id`` (case-insensitive),
    like the ``model_prices`` lookup."""
    lowered = model_id.lower()
    hits = [k for k in table if isinstance(k, str) and k and k.lower() in lowered]
    return table[max(hits, key=len)] if hits else None


def model_context_window(model_id: str | None) -> tuple[int | None, str]:
    """``(input context window in tokens, source)`` of the architect model: the
    ``assistant_context_window_tokens`` override (``config``), else the model's
    ``model_context_windows`` entry or its refreshed ``model_prices`` entry's
    ``max_input_tokens`` (``model``), else ``(None, "fallback")``."""
    settings = get_settings()
    if settings.assistant_context_window_tokens > 0:
        return settings.assistant_context_window_tokens, "config"
    if model_id:
        window = _longest_key(settings.model_context_windows or {}, model_id)
        if not isinstance(window, int) or window <= 0:
            priced = {k: v.get("max_input_tokens") for k, v in (settings.model_prices or {}).items()
                      if isinstance(v, dict) and isinstance(v.get("max_input_tokens"), int)}
            window = _longest_key(priced, model_id)
        if isinstance(window, int) and window > 0:
            return window, "model"
    return None, "fallback"


@dataclass(frozen=True)
class ReplayBudget:
    """How large one composed request may be, and in what unit it is measured."""

    unit: str  # "tokens" (estimated) | "chars" (the model's window is unknown)
    limit: int
    max_turns: int
    source: str  # config | model | fallback
    model_id: str | None = None
    context_window_tokens: int | None = None

    def measure(self, text: str) -> int:
        return estimate_tokens(text) if self.unit == "tokens" else len(text)

    def overhead(self, chars: int) -> int:
        """A fixed framing allowance given in characters, in this budget's unit."""
        return -(-chars // 4) if self.unit == "tokens" else chars

    def as_dict(self) -> dict[str, Any]:
        return {"unit": self.unit, "limit": self.limit, "max_turns": self.max_turns,
                "source": self.source, "model_id": self.model_id,
                "context_window_tokens": self.context_window_tokens,
                "window_share": REPLAY_WINDOW_SHARE}


def budget_for_model(model_id: str | None) -> ReplayBudget:
    """The replay budget of an architect running ``model_id``:
    ``min(window × REPLAY_WINDOW_SHARE, assistant_replay_max_tokens)`` estimated
    tokens, or ``MAX_REPLAY_CHARS`` characters when the window is unknown."""
    settings = get_settings()
    max_turns = max(1, int(settings.assistant_replay_max_turns or MAX_REPLAY_TURNS))
    window, source = model_context_window(model_id)
    if window is None:
        return ReplayBudget("chars", MAX_REPLAY_CHARS, max_turns, source, model_id)
    limit = int(window * REPLAY_WINDOW_SHARE)
    if settings.assistant_replay_max_tokens > 0:
        limit = min(limit, settings.assistant_replay_max_tokens)
    return ReplayBudget("tokens", limit, max_turns, source, model_id, window)


def replay_budget(db: Session | None, workspace_id: str | None) -> ReplayBudget:
    """The budget of the workspace's installed architect preset (its stored model)."""
    agent = (system_agents.find_installed(db, workspace_id, PRESET)
             if db is not None and workspace_id is not None else None)
    model_id = (agent.spec or {}).get("model_id") if agent is not None else None
    return budget_for_model(model_id if isinstance(model_id, str) and model_id else None)


def _budget_of(conversation: AssistantConversation) -> ReplayBudget:
    return replay_budget(object_session(conversation), conversation.workspace_id)


def check_retry(db: Session, conversation: AssistantConversation, turn: int) -> None:
    """A retry names the conversation's LATEST turn, and only one that failed."""
    rows = [m for m in _messages(db, conversation.id) if m.turn == turn]
    latest = max((m.turn for m in _messages(db, conversation.id)), default=0)
    failed = any(m.role == "error" and m.name not in (PROPOSAL_REJECTED_NAME, TURN_RETRIED_NAME)
                 for m in rows)
    if not rows or turn != latest or not failed:
        raise AppError(
            "assistant.retry_not_allowed",
            "only the latest turn, and only a failed one, can be retried",
            {"turn": turn, "latest": latest}, status_code=409,
        )


def check_prompt(conversation: AssistantConversation, prompt: str) -> None:
    """The current message is never truncated: too large for the final request → 413."""
    if len(prompt) > MAX_PROMPT_CHARS or len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise AppError(
            "assistant.prompt_too_large",
            f"the message exceeds {MAX_PROMPT_CHARS} characters / {MAX_PROMPT_BYTES} bytes",
            {"max_chars": MAX_PROMPT_CHARS, "max_bytes": MAX_PROMPT_BYTES}, status_code=413,
        )
    budget = _budget_of(conversation)
    preamble = _preamble(conversation, inline=True)
    if budget.measure(preamble) + budget.measure(prompt) + budget.overhead(200) > budget.limit:
        raise AppError(
            "assistant.prompt_too_large",
            "the message plus the protocol preamble exceeds the request budget; shorten "
            "the message or split it over several turns",
            {f"max_request_{budget.unit}": budget.limit}, status_code=413,
        )


@dataclass(frozen=True)
class ReplayWindow:
    """What one composed request carries of the transcript (assistant-context C1)."""

    replayed_turns: int
    omitted_turns: int
    # the stored turn number of the oldest replayed turn (None when none is replayed)
    first_replayed_turn: int | None
    # share of the replay budget (``ReplayBudget.limit``) the FINAL request uses
    budget_used_ratio: float
    # the budget the request was composed against (assistant-context C3)
    budget: ReplayBudget | None = None
    # how much of the budget the replayed turns took (budget units; C4 halves it)
    history_used: int = 0

    def as_dict(self) -> dict[str, Any]:
        out = {"replayed_turns": self.replayed_turns, "omitted_turns": self.omitted_turns,
               "first_replayed_turn": self.first_replayed_turn,
               "budget_used_ratio": self.budget_used_ratio}
        if self.budget is not None:
            out["budget"] = {"unit": self.budget.unit, "limit": self.budget.limit,
                             "source": self.budget.source}
        return out


def compose_messages(
    conversation: AssistantConversation, history: list[AssistantMessage], prompt: str,
    *, inline: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """The bounded ``InvokeHarness.messages`` replay and how many older turns were
    omitted from it (``compose_replay`` also reports the window).
    """
    messages, window = compose_replay(conversation, history, prompt, inline=inline)
    return messages, window.omitted_turns


def replay_turns(
    conversation: AssistantConversation, history: list[AssistantMessage],
) -> tuple[list[tuple[int, str, str | None]], list[str]]:
    """The replayable turns of ``history`` as ``(turn, member text, reply or None)``,
    oldest first, and the verdicts that ride on the NEXT member message. Paired by
    turn number; retried turns and empty rows are left out; once a proposal is stored
    its blocks in old replies are replaced by ``REPLAY_PROPOSAL_MARKER``. Shared by the
    replay (``compose_replay``) and the confirmed-items digest (``assistant.digest``)."""
    by_turn: dict[int, dict[str, list[str]]] = {}
    strip = _base_of(conversation) is not None
    retried = {m.turn for m in history if m.role == "error" and m.name == TURN_RETRIED_NAME}
    for m in history:
        if not m.text or m.turn in retried:
            continue
        if m.role == "error" and m.name == PROPOSAL_REJECTED_NAME:
            # Launchpad's own verdict on that turn's block, replayed as the member's
            # side of the NEXT turn (never as words the assistant said)
            by_turn.setdefault(m.turn, {"user": [], "assistant": [], "verdict": []})
            by_turn[m.turn]["verdict"].append(m.text)
            continue
        if m.role not in ("user", "assistant"):
            continue
        slot = by_turn.setdefault(m.turn, {"user": [], "assistant": [], "verdict": []})
        # a stored proposal is shown once, as stored, in the preamble; replaying every
        # earlier 20–60k-char block too would crowd the turns themselves out of budget
        slot[m.role].append(_strip_proposal_blocks(m.text) if strip else m.text)
    turns: list[tuple[int, str, str | None]] = []
    carried: list[str] = []
    for number, slot in sorted(by_turn.items()):
        if slot["user"]:
            turns.append((number, "\n\n".join(carried + slot["user"]),
                          "\n\n".join(slot["assistant"]) or None))
            carried = []
        carried += slot["verdict"]
    return turns, carried


def compose_replay(
    conversation: AssistantConversation, history: list[AssistantMessage], prompt: str,
    *, inline: bool = False, history_cap: int | None = None,
) -> tuple[list[dict[str, Any]], ReplayWindow]:
    """The bounded ``InvokeHarness.messages`` replay and the window it keeps.

    Turns are paired by their turn number (never by insert order): each replayed
    turn is the member's text plus the assistant's reply when there was one; a
    failed/interrupted turn is replayed with an explicit marker instead of a reply
    and counts against the budget like any other. The newest turns that fit the
    FINAL budget (preamble + catalog + turns + current message) are kept, the count
    of omitted older turns is disclosed in the preamble, and the current message is
    always sent whole (``check_prompt`` refuses one that cannot fit). The budget and
    the turn count follow the architect model (``replay_budget``); ``history_cap``
    further bounds the replayed turns (the overflow replay of C4).
    """
    budget_spec = _budget_of(conversation)
    preamble = _preamble(conversation, inline=inline)
    turns, carried = replay_turns(conversation, history)
    if carried:
        prompt = "\n\n".join(carried + [prompt])
    measure = budget_spec.measure
    fixed = measure(preamble) + measure(prompt) + budget_spec.overhead(200)
    budget = budget_spec.limit - fixed
    if history_cap is not None:
        budget = min(budget, history_cap)
    per_turn = budget_spec.overhead(80)
    kept: list[tuple[int, str, str | None]] = []
    used = 0
    for number, user_text, reply in reversed(turns):
        size = measure(user_text) + measure(reply or "") + per_turn
        if len(kept) >= budget_spec.max_turns or used + size > budget:
            break
        kept.insert(0, (number, user_text, reply))
        used += size
    omitted = len(turns) - len(kept)
    window = ReplayWindow(
        replayed_turns=len(kept), omitted_turns=omitted,
        first_replayed_turn=kept[0][0] if kept else None,
        budget_used_ratio=round(min(1.0, (fixed + used) / budget_spec.limit), 3),
        budget=budget_spec, history_used=used,
    )
    if omitted:
        covered = digest.covered_through(conversation)
        summarized = (
            f" Turns up to {covered} are summarized under \"Summary of earlier turns\" "
            "above; that summary may be incomplete." if covered else ""
        )
        preamble += (
            f"\n\n> Replay note: {omitted} earlier turn(s) of this conversation were omitted "
            f"to fit the request.{summarized} Ask the member to restate anything you need "
            "from them."
        )
    messages: list[dict[str, Any]] = []
    pending_user: list[str] = []
    for _number, user_text, reply in kept:
        pending_user.append(user_text)
        if reply is None:
            pending_user.append("(no assistant reply was produced for the message above)")
            continue
        messages.append({"role": "user", "content": [{"text": "\n\n".join(pending_user)}]})
        messages.append({"role": "assistant", "content": [{"text": reply}]})
        pending_user = []
    pending_user.append(prompt)
    messages.append({"role": "user", "content": [{"text": "\n\n".join(pending_user)}]})
    first = messages[0]["content"][0]["text"]
    messages[0]["content"][0]["text"] = preamble + "\n\n---\n\n## Member message\n\n" + first
    return messages, window


def context_window(db: Session, row: AssistantConversation) -> dict[str, Any]:
    """The window the NEXT turn's request would replay (``GET`` detail: the console
    draws its "no longer in context" divider after a reload too). The same
    ``compose_replay`` as a turn, with an empty message and the larger inline
    preamble; never calls the model. A turn in flight is not part of its own replay."""
    history = [m for m in _messages(db, row.id)
               if row.active_turn is None or m.turn != row.active_turn]
    _replay, window = compose_replay(row, history, "", inline=True)
    return window.as_dict()


def context_trimmed(
    db: Session, conversation_ids: list[str], workspace_id: str | None = None,
) -> set[str]:
    """The listed conversations whose next turn surely omits older turns: more
    replayable turns than the budget's turn count, or more replayable text than the
    whole request budget (in tokens, at least a quarter of the characters). One cheap
    query (lengths, never text); a lower bound of ``context_window`` — a conversation
    it misses still shows its divider on open."""
    if not conversation_ids:
        return set()
    budget = replay_budget(db, workspace_id) if workspace_id else budget_for_model(None)
    rows = db.execute(
        select(AssistantMessage.conversation_id, AssistantMessage.turn,
               AssistantMessage.role, AssistantMessage.name,
               func.length(AssistantMessage.text))
        .where(AssistantMessage.conversation_id.in_(conversation_ids),
               AssistantMessage.role.in_(("user", "assistant", "error")))
    ).all()
    retried = {(cid, turn) for cid, turn, role, name, _n in rows
               if role == "error" and name == TURN_RETRIED_NAME}
    turns: dict[str, set[int]] = {}
    chars: dict[str, int] = {}
    for cid, turn, role, _name, size in rows:
        if role == "error" or (cid, turn) in retried or not size:
            continue
        if role == "user":
            turns.setdefault(cid, set()).add(turn)
        chars[cid] = chars.get(cid, 0) + size
    return {cid for cid in conversation_ids
            if len(turns.get(cid, ())) > budget.max_turns
            or budget.overhead(chars.get(cid, 0)) > budget.limit}


# ---------------------------------------------------------------------------
# revisions
# ---------------------------------------------------------------------------


def _allocate_revision(db: Session, conversation_id: str) -> int:
    """Next revision number, unique per conversation, allocated inside the caller's
    write transaction (which already holds the conversation lock)."""
    db.execute(
        update(AssistantConversation)
        .where(AssistantConversation.id == conversation_id)
        .values(revision_seq=AssistantConversation.revision_seq + 1)
    )
    revision = db.execute(
        select(AssistantConversation.revision_seq)
        .where(AssistantConversation.id == conversation_id)
    ).scalar_one()
    if revision > MAX_REVISIONS:
        db.rollback()
        raise AppError(
            "assistant.conversation_full",
            f"this conversation reached {MAX_REVISIONS} proposal revisions; start a new one",
            {"max_revisions": MAX_REVISIONS}, status_code=409,
        )
    return revision


def _supersede_drafts(db: Session, conversation_id: str) -> None:
    db.execute(
        update(AssistantProposal)
        .where(
            AssistantProposal.conversation_id == conversation_id,
            AssistantProposal.status.in_(("draft", "invalid")),
        )
        .values(status="superseded")
    )


def effective_raw(
    db: Session, conversation_id: str, raw: Any, *, source: str,
    approved: dict[str, Any] | None,
) -> Any:
    """``raw`` with the member's explicit preparation applied — what validation and
    storage actually see. Shared by ``record_proposal`` and the in-turn submission
    check, so a submission accepted mid-reply is recorded with the same verdict."""
    if approved is not None:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                pass  # ordinary validation still reports malformed model output
        if source == "member":
            preparation.require_matching_resources(raw, approved)
        elif isinstance(raw, dict):
            raw = {**raw, **approved}
    elif source == "model":
        conversation = db.get(AssistantConversation, conversation_id)
        state = conversation.preparation or {}
        # Explicit member selections are authoritative, even when the model omits
        # them. Legacy conversations retain their original proposal behavior.
        if state.get("selection_set"):
            parsed, _ = proposal_contract.parse_content(raw)
            if parsed is not None:
                raw = {**proposal_contract.content_dump(parsed),
                       "skills": state.get("skills", []),
                       "knowledge_bases": state.get("knowledge_bases", [])}
                if state.get("tools_selection_set"):
                    raw["tools"] = state.get("tools", [])
    return raw


def record_proposal(
    db: Session,
    conversation_id: str,
    catalog: dict[str, Any],
    workspace_id: str | None,
    raw: Any,
    *,
    source: str,
    created_by: str,
    extra_errors: list[str] | None = None,
) -> AssistantProposal:
    """Store one new revision inside the caller's locked transaction (no commit):
    valid → ``draft`` with bindings; otherwise ``invalid`` with the errors and the
    bounded raw object. Explicit member preparation overrides resource lists in a
    well-shaped model proposal before reference validation."""
    approved = preparation.approved_resources(db, conversation_id)
    raw = effective_raw(db, conversation_id, raw, source=source, approved=approved)
    content, display, errors = proposal_contract.validate(raw, catalog)
    errors = list(extra_errors or []) + errors
    if proposal_contract.serialized_bytes(display) > proposal_contract.PROPOSAL_MAX_BYTES:
        # the NORMALIZED content (defaults filled in) is what gets stored and hashed;
        # it must respect the same cap as the raw input
        display = {"_rejected": "normalized proposal exceeds the size limit"}
        errors = errors + [
            f"normalized proposal exceeds {proposal_contract.PROPOSAL_MAX_BYTES} bytes"]
    valid = content is not None and not errors
    bindings = proposal_contract.resource_bindings(content, catalog) if valid else None
    revision = _allocate_revision(db, conversation_id)
    _supersede_drafts(db, conversation_id)
    row = AssistantProposal(
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        revision=revision,
        source=source,
        content=display,
        content_hash=proposal_contract.revision_hash(display, bindings),
        bindings=bindings,
        validation_errors=errors,
        status="draft" if valid else "invalid",
        created_by=created_by,
    )
    db.add(row)
    db.flush()
    if valid and approved is None:
        conversation = db.get(AssistantConversation, conversation_id)
        state = conversation.preparation or {}
        if not state.get("selection_set") or (
            state.get("skills", []) != display["skills"]
            or state.get("knowledge_bases", []) != display["knowledge_bases"]
            or state.get("tools", []) != display["tools"]
            or (source == "member" and not state.get("tools_selection_set"))
        ):
            # A valid model proposal also changes legacy preparation's projection.
            # Advance its revision so a stale rail cannot overwrite the new selection.
            conversation.preparation = {
                **state, "revision": state.get("revision", 0) + 1,
                "skills": display["skills"], "knowledge_bases": display["knowledge_bases"],
                "tools": display["tools"],
                "tools_selection_set": source == "member"
                or bool(state.get("tools_selection_set")),
                "selection_set": source == "member" or bool(state.get("selection_set")),
            }
    return row


# ---------------------------------------------------------------------------
# turns
# ---------------------------------------------------------------------------


def _model_proposal_input(
    db: Session, conversation_id: str,
    block: str | None, block_errors: list[str],
    patch: str | None, patch_errors: list[str],
) -> tuple[Any, list[str]]:
    """What a reply hands ``record_proposal``: ``(raw, extra_errors)``, or ``(None,
    errors)`` when there is nothing to validate. A change block is applied to the
    stored patch base here, so the result is validated exactly like a full block."""
    if (block is not None or block_errors) and (patch is not None or patch_errors):
        return None, ["reply carries both a complete proposal and a proposal change; "
                      "send exactly one"]
    if block is not None or block_errors:
        raw: Any = block if block is not None else {}
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                pass  # kept as the string; parse_content reports the JSON error
        return raw, block_errors
    if patch_errors:
        return None, patch_errors
    base = patch_base(db, conversation_id)
    if base is None:
        return None, ["there is no stored proposal to change yet; send the complete proposal"]
    return proposal_contract.apply_patch(base.content, patch, base_revision=base.revision)


def record_unusable(
    db: Session, conversation_id: str, workspace_id: str | None, errors: list[str], *,
    created_by: str,
) -> AssistantProposal:
    """An ``invalid`` revision for a reply whose proposal could not even be assembled
    (a change that does not apply, two kinds of block). It stores only a marker, so the
    revision before it stays the base the next change is written against."""
    display = {"_rejected": "the proposal in this reply could not be assembled"}
    revision = _allocate_revision(db, conversation_id)
    _supersede_drafts(db, conversation_id)
    row = AssistantProposal(
        workspace_id=workspace_id, conversation_id=conversation_id, revision=revision,
        source="model", content=display,
        content_hash=proposal_contract.revision_hash(display, None), bindings=None,
        validation_errors=errors, status="invalid", created_by=created_by,
    )
    db.add(row)
    db.flush()
    return row


def _persist_partial(
    db: Session, conversation: AssistantConversation | tuple[str, str | None], turn: int,
    token: str, session_id: str, text: str, error: str, trace: dict[str, Any] | None = None,
) -> bool:
    """Persist a partial/failed turn — only while this worker still holds the claim
    (a reclaimed turn's late worker writes nothing). ``conversation`` may be the plain
    ``(id, workspace_id)`` pair: the finalizer runs after the owning session may have
    been closed, so it must not touch a (detached) ORM instance."""
    if isinstance(conversation, tuple):
        conversation_id, workspace_id = conversation
    else:
        conversation_id, workspace_id = conversation.id, conversation.workspace_id
    _lock_conversation(db, conversation_id)
    if not _holds_claim(db, conversation_id, turn, token):
        db.rollback()
        return False
    if text:
        db.add(AssistantMessage(
            workspace_id=workspace_id, conversation_id=conversation_id,
            turn=turn, role="assistant", text=text, runtime_session_id=session_id,
        ))
    if trace is not None:  # before the error row: a failed turn's last row stays its error
        db.add(_trace_row((conversation_id, workspace_id), turn, session_id, trace))
    db.add(AssistantMessage(
        workspace_id=workspace_id, conversation_id=conversation_id,
        turn=turn, role="error", text=kept_reason(error, 4000), runtime_session_id=session_id,
    ))
    db.commit()
    return True


class _ClaimLost(AppError):
    """Raised inside a turn when its claim was taken over: writes stop immediately."""

    def __init__(self) -> None:
        super().__init__(
            "assistant.turn_superseded",
            "this turn's claim was taken over; nothing was written or invoked for it",
            status_code=409,
        )


class TurnRun:
    """Ownership handle for one streaming turn.

    The response object (not garbage collection) drives cleanup: ``cancel`` flags
    the run, closes the upstream event stream so a blocked read returns, and then
    closes the generator (bounded retries while it is still executing in the
    worker thread) so ``run_turn``'s ``finally`` persists the partial answer as an
    interrupted turn and releases the claim. Closing the transport is not a claim
    that the AWS-side computation stopped.
    """

    def __init__(self) -> None:
        self.cancelled = False
        self.upstream: Any = None
        self.generator: Iterator[Any] | None = None  # the response body iterator
        self.inner: Iterator[dict[str, Any]] | None = None  # run_turn itself
        self.finished = False
        self._lock = threading.Lock()

    def attach_upstream(self, stream: Any) -> None:
        self.upstream = stream
        if self.cancelled:
            self._close_upstream()

    def _close_upstream(self) -> None:
        close = getattr(self.upstream, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # pragma: no cover — best effort
                pass

    def signal(self) -> None:
        """Non-blocking: mark cancelled and close the upstream stream so a worker
        blocked in the read returns NOW — called from the response's own disconnect
        handling before anything waits for the worker to unwind."""
        with self._lock:
            if self.finished:
                return
            self.cancelled = True
        self._close_upstream()

    def cancel(self, wait_s: float = 5.0) -> None:
        with self._lock:
            if self.finished:
                return
            self.cancelled = True
        self._close_upstream()
        deadline = time.monotonic() + wait_s
        # outer (response body) first, then run_turn itself: explicit, never refcount-
        # or GC-dependent
        for gen in (self.generator, self.inner):
            if gen is None:
                continue
            while True:
                try:
                    gen.close()  # raises GeneratorExit at the pending yield → finally runs
                    break
                except ValueError:  # "generator already executing" in the worker thread
                    if time.monotonic() > deadline:
                        logger.warning("assistant: turn generator still executing after %.1fs",
                                       wait_s)
                        return
                    time.sleep(0.02)
                except Exception:  # pragma: no cover — cleanup must not raise
                    logger.exception("assistant: closing the turn generator failed")
                    break


def harness_tool_overrides(
    workspace: WorkspaceContext, agent: Agent,
) -> tuple[list[dict[str, Any]], list[str] | None] | None:
    """``(tools, allowedTools)`` for a turn that offers ``submit_proposal``.

    ``InvokeHarness.tools`` REPLACES the configured list for the request, so the
    preset's deployed tools (read back, with their resolved aliases and auth) are sent
    with the inline function, and its ``allowedTools`` gains the inline pattern.
    Fail-soft: without the read-back the turn runs without the tool and the model
    falls back to fenced blocks."""
    try:
        detail = hc.get_harness(control_client(workspace), agent.resource_id)
    except Exception as exc:  # noqa: BLE001 — the fenced protocol still works
        logger.warning("assistant: preset tool read-back failed (%s); no inline submission",
                       _short(exc))
        return None
    tools = [t for t in detail.get("tools") or [] if isinstance(t, dict)]
    if any(t.get("name") == submission.TOOL_NAME for t in tools):
        return None
    allowed = detail.get("allowedTools")
    return ([*tools, submission.TOOL],
            None if allowed is None else [*allowed, submission.ALLOWED_PATTERN])


def _submissions(
    db: Session, conversation: AssistantConversation,
) -> submission.Submissions:
    """The turn's submission state: the stored base, the catalog snapshot, and a
    validator that sees exactly what ``record_proposal`` will (same preparation merge,
    same normalized-size cap), run on the producer thread with its own session."""
    conversation_id = conversation.id
    catalog = dict(conversation.catalog or {})
    base = patch_base(db, conversation_id)

    def validate(raw: Any) -> tuple[Any, list[str]]:
        with SessionLocal() as own:
            approved = preparation.approved_resources(own, conversation_id)
            try:
                raw = effective_raw(own, conversation_id, raw, source="model",
                                    approved=approved)
            except AppError as exc:
                return None, [exc.message]
        _content, display, errors = proposal_contract.validate(raw, catalog)
        if proposal_contract.serialized_bytes(display) > proposal_contract.PROPOSAL_MAX_BYTES:
            errors = [*errors, "normalized proposal exceeds "
                      f"{proposal_contract.PROPOSAL_MAX_BYTES} bytes"]
        return display, errors

    return submission.Submissions(
        validate,
        base_revision=base.revision if base is not None else None,
        base_content=dict(base.content) if base is not None else None,
        candidate_revision=(conversation.revision_seq or 0) + 1,
    )


CONTEXT_OVERFLOW_CODE = "harness.context_window_exceeded"
# ``name`` of the hidden SESSION_ROLE row that records a turn's trace attributes: the
# replay window it was composed with and the tool results its execution streamed.
TURN_TRACE_NAME = "turn_trace"


class _ToolResultMeter:
    """A data-plane client stand-in that counts the tool results a Harness execution
    streams back (assistant-context C4): they accumulate inside the execution, out of
    the replay budget's sight, and are what overflows a model's context window."""

    def __init__(self, client: Any, stats: dict[str, int]) -> None:
        self._client = client
        self._stats = stats

    def invoke_harness(self, **kwargs: Any) -> dict[str, Any]:
        response = self._client.invoke_harness(**kwargs)
        return {**response, "stream": _MeteredStream(response["stream"], self._stats)}


class _MeteredStream:
    def __init__(self, stream: Any, stats: dict[str, int]) -> None:
        self._stream = stream
        self._stats = stats

    def __iter__(self) -> Iterator[dict[str, Any]]:
        for event in self._stream:
            if isinstance(event, dict):
                self._count(event)
            yield event

    def _count(self, event: dict[str, Any]) -> None:
        start = (event.get("contentBlockStart") or {}).get("start") or {}
        result = start.get("toolResult")
        if isinstance(result, dict):
            self._stats["tool_results"] += 1
            self._stats["tool_result_chars"] += _result_chars(result.get("content"))
        delta = (event.get("contentBlockDelta") or {}).get("delta") or {}
        self._stats["tool_result_chars"] += _result_chars(delta.get("toolResult"))

    def close(self) -> None:
        close = getattr(self._stream, "close", None)
        if callable(close):
            close()


def _result_chars(parts: Any) -> int:
    if not isinstance(parts, list):
        return 0
    total = 0
    for part in parts:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            total += len(part["text"])
        elif "json" in part:
            total += len(json.dumps(part["json"], ensure_ascii=False, default=str))
    return total


def _new_tool_stats() -> dict[str, int]:
    return {"tool_results": 0, "tool_result_chars": 0}


def _trace_row(ids: tuple[str, str | None], turn: int, session_id: str,
               trace: dict[str, Any]) -> AssistantMessage:
    conversation_id, workspace_id = ids
    return AssistantMessage(
        workspace_id=workspace_id, conversation_id=conversation_id, turn=turn,
        role=SESSION_ROLE, name=TURN_TRACE_NAME,
        text=json.dumps(trace, ensure_ascii=False, sort_keys=True)[:4000],
        runtime_session_id=session_id,
    )


def _turn_trace(window: ReplayWindow, stats: dict[str, int],
                exc: BaseException | None = None) -> dict[str, Any]:
    """One turn's trace attributes: the window its final attempt replayed and the
    tool results that attempt's execution streamed (input for tuning
    ``REPLAY_WINDOW_SHARE``), logged and kept on a hidden ledger row."""
    trace: dict[str, Any] = {
        **stats,
        "replayed_turns": window.replayed_turns, "omitted_turns": window.omitted_turns,
        "budget_used_ratio": window.budget_used_ratio,
    }
    if window.budget is not None:
        trace["budget_unit"], trace["budget_limit"] = window.budget.unit, window.budget.limit
    if exc is not None:
        trace["error"] = str(getattr(exc, "code", None) or type(exc).__name__)
    logger.info("assistant: turn trace %s", json.dumps(trace, sort_keys=True))
    return trace


def turn_trace(db: Session, conversation_id: str, turn: int) -> dict[str, Any] | None:
    """The recorded trace attributes of one turn (None before it finished)."""
    row = db.execute(
        select(AssistantMessage.text)
        .where(AssistantMessage.conversation_id == conversation_id,
               AssistantMessage.turn == turn, AssistantMessage.role == SESSION_ROLE,
               AssistantMessage.name == TURN_TRACE_NAME)
        .order_by(AssistantMessage.id.desc()).limit(1)
    ).scalar_one_or_none()
    try:
        return json.loads(row) if row else None
    except ValueError:
        return None


def _replayable_turn_error(exc: BaseException) -> bool:
    """Transient upstream failures, plus a model call cut off at ``max_tokens``: live
    2026-10-05 a proposal call stopped there 40 s in, far short of the 65 536-token
    budget (the manual retry wrote the 11 k-token proposal in 3 min). A turn whose tool
    results overflowed the model's context window is replayed too, with less history
    (``OVERFLOW_HISTORY_SHARE``). Timeouts and iteration limits are never replayed."""
    from app.evaluation.service import transient_invoke_error

    if getattr(exc, "code", None) == CONTEXT_OVERFLOW_CODE:
        return True
    if getattr(exc, "code", None) == "harness.execution_limit":
        detail = getattr(exc, "detail", None)
        return isinstance(detail, dict) and detail.get("stop_reason") == "max_tokens"
    return (transient_invoke_error(exc)
            and getattr(exc, "code", None) != "harness.execution_timeout")


def run_turn(
    db: Session,
    conversation: AssistantConversation,
    row: Workspace,
    workspace: WorkspaceContext,
    identity: Identity,
    prompt: str,
    run: TurnRun | None = None,
    retry_of: int | None = None,
) -> Iterator[dict[str, Any]]:
    """One assistant turn as SSE-ready events:
    ``meta → (tool|delta)* → (proposal)? → done`` or ``error``.

    The turn number is claimed atomically first; the user row — carrying the fresh
    private runtime session id — is committed before the data-plane call; the reply
    and any proposal land together in one locked transaction once the stream
    completed. A stream that errors, or is closed by the client before completion,
    persists the partial answer with an ``error`` row (no proposal) and releases the
    claim. A transient upstream failure is first replayed ``TURN_TRANSIENT_RETRIES``
    times in a fresh Harness session: the failed attempt's partial text and tool rows
    are discarded, any inline submission it made is forgotten, and a ``retry`` event
    tells the client to clear what it streamed.
    """
    run = run or TurnRun()
    agent = _require_available(db, row)
    check_prompt(conversation, prompt)
    conversation_id = conversation.id
    turn, token = claim_turn(db, conversation_id)  # durable claim + live publication
    conversation = db.get(AssistantConversation, conversation_id)
    ids = (conversation_id, conversation.workspace_id)  # plain values for the finalizer
    session_id = hc.new_session_id()
    parts: list[str] = []
    terminal = False  # True once a terminal row (reply or error) was persisted
    producer: threading.Thread | None = None

    def owned() -> bool:
        with _LIVE_TURNS_LOCK:
            live = _LIVE_TURNS.get(conversation_id) == token
        return live and _holds_claim(db, conversation_id, turn, token)

    try:
        overrides = harness_tool_overrides(workspace, agent)
        submissions = _submissions(db, conversation) if overrides is not None else None
        history = [m for m in _messages(db, conversation_id) if m.turn != turn]
        if retry_of is not None:  # the retried exchange is not replayed (see TURN_RETRIED_NAME)
            history = [m for m in history if m.turn != retry_of]
        messages, window = compose_replay(conversation, history, prompt,
                                          inline=overrides is not None)
        # the request an overflowed execution is replayed with (C4): the same message
        # with a share of the history — composed here, the producer never reads ``db``
        overflow_messages, overflow_window = messages, window
        if window.replayed_turns:
            overflow_messages, overflow_window = compose_replay(
                conversation, history, prompt, inline=overrides is not None,
                history_cap=int(window.history_used * OVERFLOW_HISTORY_SHARE))
        # the FIRST write is fenced like every other one: composing the replay took
        # time, and ownership may have been replaced meanwhile
        _lock_conversation(db, conversation_id)
        if not owned():
            db.rollback()
            raise _ClaimLost()
        conversation = db.get(AssistantConversation, conversation_id)
        db.add(AssistantMessage(
            workspace_id=conversation.workspace_id, conversation_id=conversation_id,
            turn=turn, role="user", text=prompt, runtime_session_id=session_id,
            author=identity.username,
        ))
        if retry_of is not None:
            db.add(AssistantMessage(
                workspace_id=conversation.workspace_id, conversation_id=conversation_id,
                turn=retry_of, role="error", name=TURN_RETRIED_NAME,
                text=f"retried in turn {turn}",
            ))
        if not conversation.title:
            conversation.title = conversation_title(prompt)
        conversation.preset_agent_id = agent.id
        db.commit()
        yield {"event": "meta", "data": {"conversation_id": conversation_id, "turn": turn,
                                         "session_id": session_id, "agent": agent.name,
                                         "omitted_turns": window.omitted_turns,
                                         "first_replayed_turn": window.first_replayed_turn,
                                         "context": window.as_dict()}}
        try:
            actor = scoped_actor(agent.id, identity.username)
            # Upstream production runs in its own thread; this generator only ever
            # waits on the queue for one heartbeat interval at a time. The response
            # layer can therefore always reach a send/cancel point promptly, and a
            # disconnect closes the upstream (unblocking the producer) instead of
            # waiting behind an uncancellable blocked read.
            events: queue.Queue = queue.Queue()
            tool_rows: dict[str, int] = {}  # toolUseId -> ledger row awaiting its input

            invoke_extra: dict[str, Any] = {}
            if overrides is not None:
                invoke_extra = {"tools": overrides[0], "allowed_tools": overrides[1],
                                "inline_tools": frozenset({submission.TOOL_NAME})}

            # plain values: the producer thread must never lazy-load through ``db``
            # (the consumer's session), which a rollback below has already expired
            harness_arn = agent.arn

            # the current attempt's Harness session (a replay starts a fresh one), its
            # request (an overflow replay sends less history) and tool-result counts
            attempt_session = [session_id]
            attempt_request = [messages]
            attempt_stats = [_new_tool_stats()]
            attempt_window = [window]

            def produce() -> None:
                attempt = 0
                while True:
                    try:
                        attempt_once()
                        events.put(("end", None))
                        return
                    except BaseException as exc:  # surfaced to the consumer below
                        if (attempt < TURN_TRANSIENT_RETRIES and not run.cancelled
                                and _replayable_turn_error(exc)):
                            attempt += 1
                            attempt_session[0] = hc.new_session_id()
                            if submissions is not None:
                                submissions.reset()
                            failed_stats = attempt_stats[0]
                            attempt_stats[0] = _new_tool_stats()
                            overflow = getattr(exc, "code", None) == CONTEXT_OVERFLOW_CODE
                            if overflow:
                                attempt_request[0] = overflow_messages
                                attempt_window[0] = overflow_window
                            logger.warning("assistant: turn %s replayed after %s (tool results "
                                           "%d, %d chars)", turn, _short(exc),
                                           failed_stats["tool_results"],
                                           failed_stats["tool_result_chars"])
                            # the new session is on the ledger before its data-plane call
                            # (like the first one): wait for the consumer to record it
                            recorded = threading.Event()
                            events.put(("retry", {"attempt": attempt, "reason": _short(exc),
                                                  "session_id": attempt_session[0],
                                                  "recorded": recorded,
                                                  "overflow": overflow,
                                                  "tool_stats": failed_stats}))
                            deadline = time.monotonic() + RETRY_RECORD_WAIT_S
                            while not recorded.wait(HEARTBEAT_S):
                                if run.cancelled or time.monotonic() > deadline:
                                    break
                            if recorded.is_set() and not run.cancelled:
                                continue
                        events.put(("error", exc))
                        return

            def attempt_once() -> None:
                request = attempt_request[0]
                client = _ToolResultMeter(data_client(workspace), attempt_stats[0])
                while True:
                    handoff: list[dict[str, Any]] | None = None
                    for produced in hc.invoke_harness_events(
                        client, harness_arn, request,
                        session_id=attempt_session[0], actor_id=actor,
                        on_stream=run.attach_upstream, **invoke_extra,
                    ):
                        if produced["event"] == "handoff":
                            handoff = produced["data"]["calls"]
                            continue
                        if (produced["event"] == "tool_input"
                                and produced["data"].get("name") == submission.TOOL_NAME):
                            continue  # summarized from the complete input below
                        events.put(("event", produced))
                        if run.cancelled:
                            break
                    if handoff is None or run.cancelled or submissions is None:
                        break
                    # the inline handoff: Launchpad's own verdict, answered on the
                    # SAME session so the Harness resumes the paused execution
                    results = []
                    for call in handoff:
                        events.put(("event", {"event": "tool_input", "data": {
                            "name": call["name"], "id": call["id"],
                            "input": submission.input_summary(call["input"])}}))
                        verdict = (submissions.handle(call["input"])
                                   if call["name"] == submission.TOOL_NAME
                                   else {"status": "rejected",
                                         "errors": [f"unknown tool {call['name']}"]})
                        results.append({"toolResult": {
                            "toolUseId": call["id"], "status": "success",
                            "content": [{"text": json.dumps(verdict, ensure_ascii=False)}],
                        }})
                    request = [{"role": "user", "content": results}]

            # no data-plane call without CURRENT ownership
            _lock_conversation(db, conversation_id)
            if not owned():
                db.rollback()
                raise _ClaimLost()
            db.rollback()
            producer = threading.Thread(target=produce, daemon=True,
                                        name=f"assistant-turn-{conversation_id[:8]}-{turn}")
            producer.start()
            while True:
                try:
                    kind, event = events.get(timeout=HEARTBEAT_S)
                except queue.Empty:
                    if run.cancelled:
                        break
                    yield {"event": "heartbeat", "data": {}}
                    continue
                if kind == "end":
                    break
                if kind == "error":
                    raise event
                if kind == "retry":
                    # the replay starts over: drop what the failed attempt streamed and its
                    # tool rows; the user row keeps the first (already invoked) session and
                    # a hidden SESSION_ROLE row reserves the new one before its call
                    parts.clear()
                    tool_rows.clear()
                    session_id = event["session_id"]
                    _lock_conversation(db, conversation_id)
                    if not _holds_claim(db, conversation_id, turn, token):
                        db.rollback()
                        raise _ClaimLost()
                    db.execute(delete(AssistantMessage).where(
                        AssistantMessage.conversation_id == conversation_id,
                        AssistantMessage.turn == turn, AssistantMessage.role == "tool"))
                    failed = event["tool_stats"]
                    db.add(AssistantMessage(
                        workspace_id=conversation.workspace_id, conversation_id=conversation_id,
                        turn=turn, role=SESSION_ROLE, name="turn_replay",
                        text=(f"replay {event['attempt']} after {event['reason']} (tool "
                              f"results {failed['tool_results']}, "
                              f"{failed['tool_result_chars']} chars)")[:4000],
                        runtime_session_id=session_id,
                    ))
                    db.commit()
                    event["recorded"].set()
                    retry_data: dict[str, Any] = {"attempt": event["attempt"],
                                                  "reason": event["reason"]}
                    if event["overflow"]:
                        # the replay sends less history: the console redraws its divider
                        retry_data["code"] = CONTEXT_OVERFLOW_CODE
                        retry_data["context"] = overflow_window.as_dict()
                        retry_data["omitted_turns"] = overflow_window.omitted_turns
                        retry_data["first_replayed_turn"] = overflow_window.first_replayed_turn
                    yield {"event": "retry", "data": retry_data}
                    continue
                if run.cancelled:
                    break  # the owner cancelled: handled as interrupted below
                if event["event"] == "tool":
                    # fenced like every other write: only the current claim holder
                    _lock_conversation(db, conversation_id)
                    if not _holds_claim(db, conversation_id, turn, token):
                        db.rollback()
                        raise _ClaimLost()
                    tool_row = AssistantMessage(
                        workspace_id=conversation.workspace_id, conversation_id=conversation_id,
                        turn=turn, role="tool", text="", name=event["data"].get("name"),
                        runtime_session_id=session_id,
                    )
                    db.add(tool_row)
                    db.commit()
                    tool_id = event["data"].get("id")
                    if tool_id is not None:
                        tool_rows[tool_id] = tool_row.id
                elif event["event"] == "tool_input":
                    # the call's arguments, bounded upstream — recorded on the row the
                    # ``tool`` event created so the transcript shows WHAT was asked
                    row_id = tool_rows.pop(event["data"].get("id"), None)
                    if row_id is not None and event["data"].get("input"):
                        _lock_conversation(db, conversation_id)
                        if not _holds_claim(db, conversation_id, turn, token):
                            db.rollback()
                            raise _ClaimLost()
                        db.execute(
                            update(AssistantMessage)
                            .where(AssistantMessage.id == row_id)
                            .values(text=event["data"]["input"])
                        )
                        db.commit()
                elif event["event"] == "delta":
                    parts.append(event["data"].get("text", ""))
                yield event
        except Exception as exc:
            _persist_partial(db, ids, turn, token, session_id, "".join(parts),
                             f"{type(exc).__name__}: {exc}",
                             trace=_turn_trace(attempt_window[0], attempt_stats[0], exc)
                             if producer is not None else None)
            terminal = True
            payload: dict[str, Any] = {"message": whole_reason(f"{type(exc).__name__}: {exc}")}
            if isinstance(exc, AppError):
                payload = {"code": exc.code, "message": whole_reason(exc.message)}
            yield {"event": "error", "data": payload}
            return
        if run.cancelled:
            # the owner cancelled while we were blocked upstream: the stream ended
            # because it was closed, not because the reply completed
            _persist_partial(db, ids, turn, token, session_id, "".join(parts),
                             "interrupted: the response stream was closed before the reply "
                             "completed")
            terminal = True
            yield {"event": "error", "data": {"message": "interrupted"}}
            return
        text = "".join(parts)
        block, block_errors = proposal_contract.extract_block(text)
        patch, patch_errors = proposal_contract.extract_patch(text)
        requirements, preparation_errors = preparation.extract(text)
        _lock_conversation(db, conversation_id)
        if not _holds_claim(db, conversation_id, turn, token):
            # our claim was reclaimed as stale while we streamed: never publish
            db.rollback()
            terminal = True
            yield {"event": "error", "data": {"code": "assistant.turn_superseded",
                                              "message": "this turn's claim expired and was "
                                                         "taken over; its reply was discarded"}}
            return
        db.add(AssistantMessage(
            workspace_id=conversation.workspace_id, conversation_id=conversation_id,
            turn=turn, role="assistant", text=text, runtime_session_id=session_id,
        ))
        trace = _turn_trace(attempt_window[0], attempt_stats[0])
        db.add(_trace_row(ids, turn, session_id, trace))
        fresh = db.get(AssistantConversation, conversation_id)
        preparation_event = None
        if requirements is not None:
            state = fresh.preparation or {}
            if requirements != state.get("requirements", []):
                fresh.preparation = {**state, "requirements": requirements,
                                     "revision": state.get("revision", 0) + 1}
        if preparation_errors:
            db.add(AssistantMessage(
                workspace_id=fresh.workspace_id, conversation_id=conversation_id,
                turn=turn, role="error", name=preparation.REJECTED_NAME,
                text=("Preparation suggestions could not be read: "
                      + "; ".join(preparation_errors))[:4000],
                runtime_session_id=session_id,
            ))
        proposal_event: dict[str, Any] | None = None
        submitted = submissions.candidate if submissions is not None else None
        if submitted is not None or block is not None or block_errors or patch is not None \
                or patch_errors:
            fresh = db.get(AssistantConversation, conversation_id)
            if submitted is not None:
                # the tool submission is the proposal; a block in the text is ignored
                raw, input_errors = submitted, []
            else:
                raw, input_errors = _model_proposal_input(
                    db, conversation_id, block, block_errors, patch, patch_errors)
            if raw is None:
                revision = record_unusable(db, conversation_id, fresh.workspace_id,
                                           input_errors, created_by=identity.username)
            else:
                revision = record_proposal(
                    db, conversation_id, fresh.catalog or {}, fresh.workspace_id, raw,
                    source="model", created_by=identity.username, extra_errors=input_errors,
                )
            if revision.status == "invalid":
                # the rejection becomes part of the transcript: the member sees it in
                # line and the next turn replays it to the model (``compose_messages``),
                # so a bad block is corrected without the member relaying the errors
                db.add(AssistantMessage(
                    workspace_id=conversation.workspace_id, conversation_id=conversation_id,
                    turn=turn, role="error", name=PROPOSAL_REJECTED_NAME,
                    text=rejection_note(revision.validation_errors or []),
                    runtime_session_id=session_id,
                ))
            proposal_event = {"event": "proposal", "data": proposal_out(db, revision)}
        if requirements is not None or proposal_event is not None:
            preparation_event = {"event": "preparation", "data": preparation.view(db, fresh)}
        db.commit()
        terminal = True
        if proposal_event is not None:
            yield proposal_event
        if preparation_event is not None:
            yield preparation_event
        yield {"event": "done", "data": {"turn": turn, "trace": trace}}
    finally:
        if not terminal:
            # GeneratorExit (client went away) or an unexpected error before the
            # terminal row: keep what the member saw, mark the turn interrupted, and
            # never derive a proposal from an incomplete reply.
            try:
                _persist_partial(
                    db, ids, turn, token, session_id, "".join(parts),
                    "interrupted: the response stream was closed before the reply completed",
                )
            except Exception:  # pragma: no cover — teardown must not mask the cause
                logger.exception("assistant: could not persist interrupted turn %s", turn)
        try:
            release_turn(db, conversation_id, turn, token)
        except Exception:  # pragma: no cover
            logger.exception("assistant: could not release turn claim %s", turn)
        with _LIVE_TURNS_LOCK:
            if _LIVE_TURNS.get(conversation_id) == token:
                del _LIVE_TURNS[conversation_id]
        # A terminal ledger row does not mean the transport is closed: on every exit
        # (completion, early error, claim loss, cancel) close the upstream stream and
        # give the producer a bounded chance to finish — never leave a blocked reader.
        run.signal()
        if producer is not None:
            producer.join(timeout=HEARTBEAT_S * 3)
            if producer.is_alive():  # pragma: no cover — logged, never hidden
                logger.warning("assistant: turn %s producer still alive after cleanup", turn)
        try:
            # the next turn's window may now omit turns the digest does not cover yet:
            # summarize them in the background (assistant-context C2), never waited on
            db.rollback()
            digest.after_turn(db, conversation_id, workspace)
        except Exception:  # noqa: BLE001 — the digest is best effort
            logger.warning("assistant: could not schedule the digest of %s", conversation_id,
                           exc_info=True)
        run.finished = True


# ---------------------------------------------------------------------------
# member edits / reject
# ---------------------------------------------------------------------------


def edit_proposal(
    db: Session, conversation: AssistantConversation, content: Any, identity: Identity
) -> AssistantProposal:
    """A member edit is a NEW revision (never a mutation of an approved one) and
    needs its own approval. The byte cap is enforced before anything is stored."""
    if proposal_contract.serialized_bytes(content) > proposal_contract.PROPOSAL_MAX_BYTES:
        raise AppError(
            "assistant.proposal_too_large",
            f"the proposal exceeds {proposal_contract.PROPOSAL_MAX_BYTES} bytes",
            {"max_bytes": proposal_contract.PROPOSAL_MAX_BYTES}, status_code=413,
        )
    conversation_id = conversation.id
    _lock_conversation(db, conversation_id)
    fresh = db.get(AssistantConversation, conversation_id)
    preparation.require_idle(fresh)
    row = record_proposal(db, conversation_id, fresh.catalog or {}, fresh.workspace_id, content,
                          source="member", created_by=identity.username)
    db.commit()
    return row


def reject_proposal(
    db: Session, conversation: AssistantConversation, revision: int, identity: Identity
) -> AssistantProposal:
    conversation_id = conversation.id
    _lock_conversation(db, conversation_id)
    row = proposal_by_revision(db, conversation_id, revision)
    preparation.require_idle(db.get(AssistantConversation, conversation_id))
    latest = latest_proposal(db, conversation_id)
    if row is None or latest is None or latest.revision != revision:
        db.rollback()
        raise AppError("assistant.proposal_stale",
                       "that proposal revision is not the current one",
                       {"current_revision": latest.revision if latest else None},
                       status_code=409)
    changed = db.execute(
        update(AssistantProposal)
        .where(AssistantProposal.id == row.id, AssistantProposal.status.in_(("draft", "invalid")))
        .values(status="rejected", rejected_by=identity.username, rejected_at=datetime.now(UTC))
    ).rowcount
    db.commit()
    db.expire_all()
    row = db.get(AssistantProposal, row.id)
    if changed != 1 and row.status == "approved":
        raise AppError("assistant.proposal_already_approved",
                       "an approved proposal cannot be rejected; its deployment already exists",
                       {"revision": row.revision, "approval": _approval_out(db, row)},
                       status_code=409)
    return row


# ---------------------------------------------------------------------------
# approval — the only executor
# ---------------------------------------------------------------------------


@dataclass
class ApprovalOutcome:
    proposal: AssistantProposal
    agent: Agent
    job_id: str | None
    deployment_id: str | None
    started: bool  # True ⇔ this call created the job (caller launches it)
    job_status: str | None = None


def _outcome(db: Session, row: AssistantProposal, *, started: bool) -> ApprovalOutcome:
    agent = db.get(Agent, row.agent_id) if row.agent_id else None
    if agent is None:  # pragma: no cover — the approval commit always links an agent
        raise AppError("assistant.approval_inconsistent",
                       "approved proposal has no agent row", status_code=500)
    job = db.get(Job, row.job_id) if row.job_id else None
    return ApprovalOutcome(row, agent, row.job_id, row.deployment_id, started,
                           job.status if job else None)


def _stale(current: AssistantProposal | None, message: str) -> AppError:
    return AppError("assistant.proposal_stale", message,
                    {"current_revision": current.revision if current else None},
                    status_code=409)


Recheck = Callable[[Session], tuple[Identity, Workspace]]


def _revalidate_caller(
    db: Session, conversation_id: str, identity: Identity, row: Workspace,
    recheck: "Recheck | None",
) -> None:
    """Current auth + permission + grant + readiness (via ``recheck``) and the immutable
    principal still collaborating on the conversation (its owner, or anyone while it is
    shared). Raises the auth error itself."""
    if recheck is not None:
        approver, fresh_row = recheck(db)
    else:
        approver, fresh_row = identity, db.get(Workspace, row.id)
    conversation = db.get(AssistantConversation, conversation_id)
    if (
        conversation is None
        or fresh_row is None
        or principal_of(approver) != principal_of(identity)
        or not may_collaborate(conversation, principal_of(approver))
    ):
        raise NotFoundError("assistant.conversation_not_found", "conversation not found")


def approve_proposal(
    db: Session,
    conversation: AssistantConversation,
    row: Workspace,
    workspace: WorkspaceContext,
    identity: Identity,
    *,
    revision: int,
    content_hash: str,
    recheck: Recheck | None = None,
) -> ApprovalOutcome:
    """Execute exactly one revision, exactly once.

    ``recheck(db)`` re-resolves the caller (account still active, still holds the
    deploy permission, still granted this workspace) and the workspace row from the
    database **inside** the write transaction, so a revocation during the catalog
    reads is honoured; without it the request-start identity is used (tests only).
    """
    conversation_id = conversation.id
    # 1. the exact requested revision — an already approved one returns its outcome
    #    even when newer revisions exist (that is the idempotent retry path)
    proposal = proposal_by_revision(db, conversation_id, revision)
    latest = latest_proposal(db, conversation_id)
    if proposal is None:
        raise _stale(latest, "that proposal revision does not exist — review the latest")
    if proposal.content_hash != content_hash:
        raise _stale(latest, "the proposal content changed since it was shown — review it again")
    if proposal.status == "approved":
        _revalidate_caller(db, conversation_id, identity, row, recheck)
        return _outcome(db, proposal, started=False)
    if proposal.status != "draft":
        raise AppError("assistant.proposal_not_approvable",
                       f"a {proposal.status} proposal cannot be approved",
                       {"status": proposal.status, "errors": proposal.validation_errors},
                       status_code=409)
    if latest is None or latest.revision != revision:
        raise _stale(latest, "that proposal revision is not the current one — review the latest")
    # 2. request-start snapshot checks (cheap refusals before any cloud read)
    if not project_can(db, identity, row.id, PERMISSION_DEPLOY):
        raise AppError("auth.permission_required",
                       f"This action requires the '{PERMISSION_DEPLOY}' permission",
                       {"permission": PERMISSION_DEPLOY}, status_code=403)
    requirements = deploy_requirements(row)
    if requirements:
        raise AppError("assistant.workspace_not_ready",
                       "this workspace cannot deploy yet: "
                       + "; ".join(m["message"] for m in requirements),
                       {"requirements": requirements}, status_code=409)
    approved = preparation.approved_resources(db, conversation_id)
    if approved is not None:
        # Old conversations may already contain a resource-changing unapproved draft.
        preparation.require_matching_resources(proposal.content, approved)
    # 3. LIVE catalog + resource identity — network I/O, outside every lock
    def winner_after_io() -> ApprovalOutcome | None:
        """A twin may have executed this exact revision while we were reading: its
        recorded outcome is authoritative — but only for a caller who is STILL the
        authorized owner right now (re-resolved), never as a way around an auth
        or ownership failure."""
        db.rollback()
        db.expire_all()
        current = db.get(AssistantProposal, proposal.id)
        if current is None or current.status != "approved":
            return None
        _revalidate_caller(db, conversation_id, identity, row, recheck)
        return _outcome(db, current, started=False)

    try:
        live_catalog = restrict_catalog(
            db, conversation.workspace_id,
            owner_viewer(db, conversation.workspace_id, conversation.owner_principal),
            preparation.live_catalog(workspace, list(conversation.preparation_sources or [])),
        )
    except Exception as exc:
        winner = winner_after_io()
        if winner is not None:
            return winner
        raise AppError(
            "assistant.catalog_unavailable",
            f"the workspace catalog could not be read: {_short(exc)}",
            {"revision": proposal.revision}, status_code=502,
        ) from exc
    winner = winner_after_io()
    if winner is not None:
        return winner
    content, _display, errors = proposal_contract.validate(proposal.content, live_catalog)
    if content is None or errors:
        raise AppError("assistant.proposal_invalid",
                       "the proposal no longer validates against the workspace: "
                       + "; ".join(errors),
                       {"errors": errors, "revision": proposal.revision}, status_code=409)
    live_bindings = proposal_contract.resource_bindings(content, live_catalog)
    if proposal.bindings is None or live_bindings != proposal.bindings:
        raise AppError(
            "assistant.bindings_changed",
            "the resources this proposal binds to changed since it was reviewed — refresh "
            "the catalog and review a new revision",
            {"revision": proposal.revision,
             "changed": proposal_contract.binding_diff(proposal.bindings, live_bindings)},
            status_code=409,
        )
    if _reserved(content.name):
        raise AppError("agent.name_reserved",
                       f"'{content.name}' is reserved for a system-managed preset",
                       {"name": content.name}, status_code=409)
    spec = proposal_contract.to_agent_spec(content, live_catalog)
    if spec.filesystem.mounts:
        # catalog mounts in stored form + the storage × network preflight, exactly as
        # the create route (routers/agents.py `_stored_storage`, storage-mounts §4.2)
        from app.services import storage_mounts

        stored = storage_mounts.normalize_spec_storage(
            db, row.id, current_project(), spec.model_dump(mode="json"), creating=True)
        storage_mounts.assert_preflight(db, workspace, stored, current_project())
        spec = AgentSpec.model_validate(stored)
    checked = skill_paths.check(db, workspace, spec)
    spec = spec.model_copy(update={"skills": checked.skills})
    # 4. ONE short write transaction: lock → recheck principal/workspace → re-read
    #    revision → name claim → revision claim → agent + deployment + job → commit
    _lock_conversation(db, conversation_id)
    try:
        if recheck is not None:
            approver, fresh_row = recheck(db)
        else:
            approver, fresh_row = identity, db.get(Workspace, row.id)
        # The principal that started the request and the principal resolved NOW must
        # be one and the same, and still collaborating (owner, or the conversation
        # is still shared): an account replaced under the same username during the
        # catalog read is not the approver.
        fresh_conversation = db.get(AssistantConversation, conversation_id)
        if (
            fresh_conversation is None
            or principal_of(approver) != principal_of(identity)
            or not may_collaborate(fresh_conversation, principal_of(approver))
        ):
            raise NotFoundError("assistant.conversation_not_found", "conversation not found")
        preparation.require_idle(fresh_conversation)
        if fresh_row is None or deploy_requirements(fresh_row):
            raise AppError("assistant.workspace_not_ready",
                           "this workspace cannot deploy yet",
                           {"requirements": deploy_requirements(fresh_row) if fresh_row else []},
                           status_code=409)
        current = db.get(AssistantProposal, proposal.id)
        if current.status == "approved":  # recheck() already ran above in this transaction
            db.rollback()
            return _outcome(db, current, started=False)
        if current.status != "draft" or current.content_hash != content_hash:
            raise _stale(latest_proposal(db, conversation_id),
                         "the proposal changed while it was being approved — review the latest")
        approved = preparation.approved_resources(db, conversation_id)
        if approved is not None:
            preparation.require_matching_resources(current.content, approved)
        now = datetime.now(UTC)
        claimed = db.execute(
            update(AssistantProposal)
            .where(AssistantProposal.id == proposal.id, AssistantProposal.status == "draft")
            .values(status="approved", approved_by=approver.username, approved_at=now)
        ).rowcount
        if claimed != 1:  # pragma: no cover — the lock serializes writers
            raise _stale(latest_proposal(db, conversation_id), "the proposal changed meanwhile")
        agent = Agent(
            workspace_id=fresh_row.id,
            name=spec.name,
            method="harness",
            status="deploying",
            spec=spec.model_dump(),
            owner=approver.username,
            # the business project the route validated (services/agent_project)
            project_id=current_project(),
        )
        # the approver (possibly a collaborator, not the conversation owner) created it
        creators.stamp(agent, Creator.of(approver))
        from app.services import project_quotas

        project_quotas.assert_capacity(db, current_project(), "max_agents")  # §11.3
        db.add(agent)
        skill_paths.remember(db, fresh_row.id, agent.project_id, checked.prefixes)
        db.flush()
        project_quotas.recheck_after_insert(db, agent.project_id, "max_agents")
        agent_names.claim_agent_name(  # 409 → rollback; names the holder only if visible
            db, fresh_row.id, spec.name, agent.id,
            viewer=visibility.viewer_for_principal(db, fresh_row, principal_of(approver)),
        )
        # PUBLIC allowed here / the network profile passes its preflight (§12.6)
        from app.deployer.pipeline import network_gate
        from app.services.workspace import context_for_workspace

        network_gate(db, context_for_workspace(agent.workspace_id), spec.model_dump())
        deployment, job = create_deployment(
            db, agent, commit=False,
            payload_extra={"assistant": {
                "conversation_id": conversation_id,
                "proposal_id": proposal.id,
                "revision": proposal.revision,
                "approved_by": approver.username,
                "content": proposal.content,
                "bindings": proposal.bindings,
                # Source metadata comes from this owner-bound conversation, not
                # proposal/browser paths. Preserve it for resumed/deleted-history jobs.
                "preparation_sources": list(fresh_conversation.preparation_sources or []),
            }},
        )
        db.execute(
            update(AssistantProposal)
            .where(AssistantProposal.id == proposal.id)
            .values(agent_id=agent.id, deployment_id=deployment.id, job_id=job.id)
        )
        db.commit()
    except (AppError, IntegrityError) as exc:
        if isinstance(exc, AppError) and exc.code.split(".")[0] in ("auth", "workspace") or (
            isinstance(exc, NotFoundError)
        ):
            db.rollback()
            raise  # an authorization/ownership failure is never converted into a success
        db.rollback()
        db.expire_all()
        current = db.get(AssistantProposal, proposal.id)
        if current is not None and current.status == "approved":
            # a racing approval of this very revision won — hand back ITS outcome, to
            # a caller who is still the authorized owner
            _revalidate_caller(db, conversation_id, identity, row, recheck)
            return _outcome(db, current, started=False)
        raise
    db.expire_all()
    proposal = db.get(AssistantProposal, proposal.id)
    logger.info("assistant: proposal %s r%s approved by %s → agent %s job %s",
                proposal.id, proposal.revision, approver.username, agent.id, job.id)
    return ApprovalOutcome(proposal, agent, job.id, deployment.id, True, "queued")


# ---------------------------------------------------------------------------
# job entry guard: the pipeline deploys the reviewed bindings or nothing
# ---------------------------------------------------------------------------

_SPEC_KEYS = ("name", "method", "model_id", "model_source", "system_prompt", "tools",
              "skills", "knowledge_bases", "memory", "max_iterations", "timeout_seconds")


def assert_job_bindings_pinned(
    payload: dict[str, Any] | None, agent: Agent, workspace: WorkspaceContext
) -> None:
    """Run at deploy-job entry (fresh or resumed) BEFORE any stage: the approved
    content must still resolve, in the live workspace, to exactly the pinned
    bindings, the KB gateway prerequisites must exist (no gateway is created), and
    the agent's stored spec must be the pinned one. Any drift raises → the job lands
    as failed without touching AWS."""
    pin = (payload or {}).get("assistant") or {}
    pinned = pin.get("bindings")
    content_raw = pin.get("content")
    if not isinstance(pinned, dict) or not isinstance(content_raw, dict):
        raise RuntimeError("assistant job has no pinned bindings — refusing to deploy")
    copies = pin.get("skill_copies") or {}
    for key in _SPEC_KEYS:
        if key == "skills" and copies:
            expected = [copies.get(path, path) for path in pinned.get("skills") or []]
            if (agent.spec or {}).get("skills") == expected:
                continue
        if (agent.spec or {}).get(key) != pinned.get(key):
            raise RuntimeError(
                f"assistant job: agent spec member '{key}' differs from the approved "
                "bindings — refusing to deploy"
            )
    live_catalog = preparation.live_catalog(workspace, pin.get("preparation_sources") or [])
    if content_raw.get("storage"):  # the agent's project's storage (storage-mounts §8.3)
        db = SessionLocal()
        try:
            live_catalog = {**live_catalog, "storage": proposal_contract.storage_catalog(
                db, workspace.id, agent.project_id)}
        finally:
            db.close()
    content, _display, errors = proposal_contract.validate(content_raw, live_catalog)
    if content is None or errors:
        raise RuntimeError("assistant job: approved proposal no longer validates in this "
                           "workspace: " + "; ".join(errors))
    live = proposal_contract.resource_bindings(content, live_catalog)
    if live != pinned:
        changed = proposal_contract.binding_diff(pinned, live)
        raise RuntimeError(
            "assistant job: reviewed resource bindings changed since approval "
            f"({', '.join(changed)}) — refusing to deploy the drifted resources; approve a "
            "fresh revision"
        )
    if content.knowledge_bases:
        res = _agent_resources(workspace)
        kb = (pinned.get("resources") or {}).get("kb_gateway") or {}
        if not (res.get("kb_gateway_id") == kb.get("gateway_id")
                and res.get("kb_gateway_arn") == kb.get("gateway_arn")
                and res.get("oauth_provider_arn") == kb.get("oauth_provider_arn")):
            raise RuntimeError("assistant job: the knowledge-base gateway this approval was "
                               "reviewed against is not the workspace's gateway anymore")


# A conversation is titled after its first message. The whole first line made a
# paragraph-long title that stretched the console's headings and dialogs (prod QA
# 2026-11-02), so it stops at the first sentence when that is short enough, and is
# otherwise cut at TITLE_MAX characters with an ellipsis.
TITLE_MAX = 40
_SENTENCE_END = re.compile(r"[。！？!?；;]|\.(?=\s|$)")


def conversation_title(prompt: str) -> str:
    """The title a conversation gets from its first message (pure)."""
    lines = [ln.strip() for ln in (prompt or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    first = " ".join(lines[0].split())
    end = _SENTENCE_END.search(first)
    if end is not None and 4 <= end.start() <= TITLE_MAX:
        return first[: end.start()]
    if len(first) <= TITLE_MAX:
        return first
    return first[: TITLE_MAX - 1].rstrip() + "…"
