# Delegation ("Delegate to other agents") Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Any `zip_runtime` (Strands) or `container` (Claude Agent SDK) agent can switch on
**Delegation**: two tools, `discover_agents` and `call_agent`, that find APPROVED Agent cards
in the workspace Registry at question time and hand the question to the best Specialist.
A "Routing agent" scenario template creates an agent whose only capability is Delegation.

**Architecture:** One in-runtime call core (`templates/agent_call_support.py.tmpl`) is shared
by Agent tools (SB-2) and Delegation, in both templates. It probes `live` before DEFAULT,
scopes the Specialist's memory actor as `<specialist>__<human>`, and counts hops with one
`agent_tool_depth`. Discovery runs in the runtime (`SearchDiscoverableRegistryRecords`), is
project-scoped, and fails closed on cards without `launchpad.agent_id`. The four-stage trace
rides the turn's `complete` event as `delegation_trace`. The A2A demo reads it through the
ordinary invoke chain (`invoke_agent_text`). Read first: `GLOSSARY.md`,
`docs/adr/0001-delegation-and-agent-tools-share-one-call-core.md`,
`docs/adr/0002-delegation-discovery-is-project-scoped-and-fails-closed.md`.

**Tech Stack:** FastAPI + Pydantic v2 (backend, `uv run`), Strands / Claude Agent SDK
generated templates, boto3 (`bedrock-agentcore`, `agent-registry`), IAM policy builders,
React + TS + vitest (frontend). V2 is the native console. V3 hosts the V2 wizard and V2
A2A demo, and has its own detail `ToolsCard` and launch page.

---

## Decisions this plan implements (from the 2026-12-01 grilling)

| # | Decision |
|---|---|
| Q1 | Delegation is a capability on any agent; "Routing agent" is a preset (scenario template) |
| Q2 | Both transports discoverable: `a2a-jsonrpc` and `agentcore-http` cards |
| Q3/Q13 | Dynamic discovery + optional allow-list (agent ids, resolved server-side; narrows, never widens) |
| Q4/Q8 | One hop counter shared with Agent tools, `AGENT_TOOL_MAX_DEPTH=3` (≤2 hops) + self-exclusion |
| Q5 | UI label "委派给其他 Agent" / "Delegate to other agents"; preset "路由 Agent" / "Routing agent" |
| Q6 | Tools return the Specialist's raw reply; the preset prompt asks for synthesis + `[via <name>]` |
| Q7 | A2A demo lists agents with Delegation on; trace comes from every delegating agent |
| Q9 | Discovery is project-scoped (ADR-0002), member visibility is not enforced in the runtime |
| Q10 | v1 delegators: `zip_runtime` + `container`. Specialists: any method incl. Harness |
| Q11/Q20 | SigV4 with the agent's own role; qualifier is **probed** (`live` then DEFAULT), never read from the card |
| Q12 | IAM: wildcard when allow-list empty, exact ARNs otherwise; shared-role mode → 422 |
| Q14/Q21 | Card metadata `launchpad.agent_id` (required, fail closed), `launchpad.inbound` + `launchpad.runtime_user` (hints); admin-run backfill |
| Q15 | Toggle in `StrandsToolsCard` / `ContainerToolsCard`; Routing agent = scenario template |
| Q16 | Specialist cost is attributed to the Specialist; documented |
| Q17 | A delegator must serve `protocol=http` |
| Q18 | `deploy_frontdesk_agent.py` posts a Routing-agent spec; the hand-written sample is deleted |
| Q21 | Shared core also fixes Agent tools' actor scoping; old memory is not migrated |

**Simplification against Q7:** the demo route and the front-desk migration ship in the
**same PR** (PR-4), so no legacy JSON path for the old front-desk is kept. Operations must
redeploy `front-desk` with the new script right after that PR lands on an environment.

## PR map

| PR | Tasks | Ships |
|---|---|---|
| PR-1 foundations | 0–6 | spike facts, `delegation` spec field + resolution, card metadata, shared call core (Agent tools fixed), IAM + boundary, env |
| PR-2 Strands | 7–8 | Strands delegation tools + trace + runtime normalizer |
| PR-3 Container | 9 | Claude Agent SDK delegation tools |
| PR-4 UI + demo + front-desk | 10–14 | demo route, Routing-agent template, V2 wizard/review, detail ToolsCard V2+V3, V3 launch page, A2A demo V2+classic, front-desk migration |
| PR-5 backfill + docs + e2e | 15–17 | card backfill, docs, real-AWS e2e on dev |

Every PR ends with `make verify` green. Per repo memory: **never `git add docs/` or `.`**.
Stage explicit paths only. Commit WIP early, because worktrees have vanished mid-verify.

## Conventions used below

- Backend commands run from `backend/`: `uv run pytest tests/<file>.py -q` (one test: add `::name`).
- Frontend commands run from `frontend/`: `npx vitest run src/<path>`.
- "Feature line" = a template line that disappears for specs without the feature
  (`templates/strands_agent/__init__.py::_feature_line`), so older specs render byte-identically.

---

# PR-1 — Foundations

### Task 0: Live spike — settle the AWS facts the code depends on

Real AWS, dev workspace (`make bootstrap` done, credentials present). This step writes no
product code. Record every answer in a `### Task 18 (follow-up found during PR-1): canary candidates of delegating / Agent-tool agents

`optimization/canary_infra.py` renders a candidate from the edited spec without resolving
`agent_tools` or `delegation` (around :232), and it calls `runtime_environment(...)` without
`agent_id` (around :252). As a result, a candidate gets no `LAUNCHPAD_AGENT_ID`: it can neither
strip its actor prefix nor exclude itself from discovery, and its allow-list carries no
server-owned ARNs.

Before writing a fix, investigate how the canary role is derived. Then resolve both lists through
`agent_tools.resolved_spec` / `delegation.resolve_for_deploy` semantics, and pass
`agent_id=<the champion's id>`. Add a test in `tests/optimization/`.

### Task 19 (follow-up found in Task 7 review): a delegating agent's card and runtime tool-name clashes

- `derive_card_skills` (`app/services/agentcore/registry.py:~118`) advertises the template's
  calculator/clock skills for every zip agent. A delegation-only router drops those tools, so
  its card should advertise a routing skill instead. Derive it from `spec.delegation` plus the
  absence of other tools, and test it.
- Remote MCP / gateway tools only reveal their names at runtime, so the schema cannot refuse
  one named `call_agent` / `discover_agents`. In `launchpad_builder_kwargs`'s delegation
  wrapper, drop such a tool with a log line before appending the delegation tools.

---

## Spike findings` section at the end of this plan,
and in memory (`agentcore-api-shape-lookup` style).

**Files:**
- Create: `backend/scripts/e2e_delegation_probe.py` (real AWS; not part of `make verify`)

> The probe script has since been removed from the repo: its findings are recorded under
> [Spike findings](#spike-findings), and its source is kept in Step 1 below.

**Step 1: Write the probe script**

```python
"""Delegation spike (real AWS): what InvokeAgentRuntime / InvokeHarness answer for a
qualifier that names no endpoint, and which IAM resources a qualified call needs.

Usage: uv run python scripts/e2e_delegation_probe.py --runtime-arn ARN [--harness-arn ARN]
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.agentcore.client import data_client  # noqa: E402
from app.services.agentcore.harness import new_session_id  # noqa: E402
from app.services.workspace import default_workspace_context  # noqa: E402


def _error(exc: Exception) -> dict:
    err = getattr(exc, "response", {}).get("Error", {})
    return {"type": type(exc).__name__, "code": err.get("Code"), "message": err.get("Message")}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--runtime-arn", required=True)
    p.add_argument("--harness-arn")
    args = p.parse_args()
    client = data_client(default_workspace_context())
    out: dict = {}
    for qualifier in ("live", "DEFAULT"):
        try:
            r = client.invoke_agent_runtime(
                agentRuntimeArn=args.runtime_arn, runtimeSessionId=new_session_id(),
                qualifier=qualifier, payload=json.dumps({"prompt": "ping"}).encode())
            out[f"runtime:{qualifier}"] = {"ok": True, "contentType": r.get("contentType")}
        except Exception as exc:  # noqa: BLE001 — the spike records whatever comes back
            out[f"runtime:{qualifier}"] = _error(exc)
    if args.harness_arn:
        for qualifier in ("live", "DEFAULT"):
            try:
                r = client.invoke_harness(
                    harnessArn=args.harness_arn, runtimeSessionId=new_session_id(),
                    actorId="probe", qualifier=qualifier,
                    messages=[{"role": "user", "content": [{"text": "ping"}]}])
                for _ in r["stream"]:
                    pass
                out[f"harness:{qualifier}"] = {"ok": True}
            except Exception as exc:  # noqa: BLE001
                out[f"harness:{qualifier}"] = _error(exc)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
```

**Step 2: Run it against one ungated runtime, one gated runtime and one Harness**

Run: `uv run python scripts/e2e_delegation_probe.py --runtime-arn <ungated> --harness-arn <ungated harness>`
Then again with `--runtime-arn <agent with endpoint_mode=live>`.
Expected: `runtime:live` on the ungated agent fails with a specific code (expected
`ResourceNotFoundException`; record the real one and its message). The gated agent answers
`live`. Both answer DEFAULT.

**Step 3: Settle the IAM shapes from the Service Authorization Reference**

Use the `aws-mcp` documentation tools (`search_documentation` / `read_documentation`). Look up
the resource ARN that `bedrock-agentcore:InvokeHarness` authorizes when a `qualifier` is passed
(harness ARN only, or a `…/harness-endpoint/<name>` child), and the action and resource for
`SearchDiscoverableRegistryRecords` (expected `agent-registry:SearchDiscoverableRegistryRecords`
on the registry ARN in `resources["registry_arn"]`).

**Step 4: Fix the constants the later tasks use**

- `_NO_ENDPOINT_CODES` in Task 4 = the code(s) from Step 2. If the answer is a
  `ValidationException`, add a message test (`"endpoint" in message.lower()`) to
  `_launchpad_no_such_endpoint`.
- The harness resource pattern in Task 5 = the answer from Step 3.

**Step 5: Commit**

```bash
git add backend/scripts/e2e_delegation_probe.py docs/plans/2026-12-01-delegation.md
git commit -m "spike(delegation): probe no-endpoint qualifier errors and IAM shapes"
```

---

### Task 1: The `delegation` spec field

**Files:**
- Create: `backend/app/schemas/delegation.py`
- Modify: `backend/app/schemas/agent.py` (field next to `agent_tools` ~:981; validator next to `_strands_builder_fields` ~:1016)
- Test: `backend/tests/test_delegation_spec.py`

**Step 1: Write the failing tests**

```python
"""Delegation (GLOSSARY.md) — where the spec field may sit."""

import pytest
from pydantic import ValidationError

from app.schemas.agent import AgentSpec

BASE = {"name": "router", "system_prompt": "Route.", "model_id": "m"}


def _spec(**over) -> AgentSpec:
    return AgentSpec(**{**BASE, **over})


def test_absent_by_default_and_never_dumped():
    spec = _spec(method="zip_runtime")
    assert spec.delegation is None
    assert "delegation" not in spec.model_dump()


@pytest.mark.parametrize("method", ["zip_runtime", "container"])
def test_zip_runtime_and_container_may_delegate(method):
    spec = _spec(method=method, delegation={"allow": [{"agent_id": "a1"}]})
    assert [a.agent_id for a in spec.delegation.allow] == ["a1"]
    assert spec.delegation.allow[0].arn is None  # server-owned, filled on resolution


@pytest.mark.parametrize("method", ["harness", "byoc", "studio"])
def test_other_methods_refuse(method):
    with pytest.raises(ValidationError, match="Delegation"):
        _spec(method=method, delegation={})


def test_a_delegator_serves_http_only():
    with pytest.raises(ValidationError, match="protocol=http"):
        _spec(method="zip_runtime", protocol="a2a", delegation={})


def test_not_with_own_code():
    with pytest.raises(ValidationError, match="code"):
        _spec(method="zip_runtime", code_bundle={"main.py": "x"}, delegation={})


def test_allow_ids_unique_and_bounded():
    with pytest.raises(ValidationError, match="unique"):
        _spec(method="zip_runtime", delegation={"allow": [{"agent_id": "a"}, {"agent_id": "a"}]})
    with pytest.raises(ValidationError):
        _spec(method="zip_runtime",
              delegation={"allow": [{"agent_id": f"a{i}"} for i in range(21)]})
```

**Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_delegation_spec.py -q`
Expected: FAIL (`AgentSpec` has no `delegation`).

**Step 3: Implement**

`backend/app/schemas/delegation.py`:

```python
"""Delegation (GLOSSARY.md; ADR-0001, ADR-0002): an agent finds Specialists in the
Registry at question time and hands a question to one of them.

``allow`` is the optional Delegation allow-list. The member sends agent ids only;
``kind`` / ``arn`` are server-owned, filled by ``services.delegation.resolve_allow`` on
save and again by the deploy's generate stage, so a client-sent ARN never reaches an IAM
grant."""

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.strands_builder import _AGENT_ID_RE

DELEGATION_METHODS = ("zip_runtime", "container")
MAX_DELEGATION_ALLOW = 20


class DelegationAllow(BaseModel):
    agent_id: str = Field(pattern=_AGENT_ID_RE)
    # ── server-owned ──
    kind: Literal["runtime", "harness"] | None = None
    arn: str | None = Field(default=None, max_length=2048)


class Delegation(BaseModel):
    allow: list[DelegationAllow] = Field(default_factory=list, max_length=MAX_DELEGATION_ALLOW)

    @model_validator(mode="after")
    def _unique(self) -> "Delegation":
        ids = [a.agent_id for a in self.allow]
        if len(ids) != len(set(ids)):
            raise ValueError("delegation.allow agent ids must be unique")
        return self


def check_delegation(spec: Any) -> None:
    """Where ``delegation`` may sit. ``spec`` is the ``AgentSpec`` (typed loosely)."""
    if spec.delegation is None:
        return
    if spec.method not in DELEGATION_METHODS:
        raise ValueError(
            "Delegation applies to the zip_runtime and container methods only in v1")
    if spec.protocol != "http":
        raise ValueError(
            "Delegation needs protocol=http — the hop counter travels only in the "
            "platform payload, so an A2A or MCP server could loop unbounded (ADR-0001)")
    if getattr(spec, "code", None) or getattr(spec, "code_bundle", None):
        raise ValueError(
            "Delegation cannot be combined with code/code_bundle — those specs deploy "
            "their own source and never render the platform template")
```

In `agent.py`, after `agent_tools` (and import `Delegation`, `check_delegation`):

```python
    # Delegation (GLOSSARY.md): discover_agents + call_agent; zip_runtime / container,
    # protocol http. The allow-list's kind/arn are server-owned (services.delegation)
    delegation: Delegation | None = Field(default=None, exclude_if=lambda v: v is None)
```

and a validator next to `_strands_builder_fields`:

```python
    @model_validator(mode="after")
    def _delegation_placement(self) -> "AgentSpec":
        check_delegation(self)
        return self
```

**Step 4: Run tests**

Run: `uv run pytest tests/test_delegation_spec.py tests/test_strands_builder.py -q`
Expected: PASS. Older specs still dump without the field.

**Step 5: Commit**

```bash
git add backend/app/schemas/delegation.py backend/app/schemas/agent.py backend/tests/test_delegation_spec.py
git commit -m "feat(delegation): spec field with placement rules"
```

---

### Task 2: Allow-list resolution + shared-role refusal

**Files:**
- Create: `backend/app/services/delegation.py`
- Modify: `backend/app/routers/agents.py` (create ~:457, redeploy ~:1161; both have `viewer`)
- Modify: `backend/app/deployer/zip_runtime.py` (`_stage_generate` ~:807), `backend/app/deployer/container.py` (`_stage_generate` :79)
- Test: `backend/tests/test_delegation_resolve.py`

Rules (Q9, Q13):
- At **save**, every allow id must be an agent the caller sees in the console
  (`agent_access.agent_in` with the request's `viewer`), of the current project (no
  cross-project shares, matching discovery), in the same workspace, and not self. A missing
  or invisible id returns 404 and an ineligible one returns 422.
- At **deploy** (generate stage), the stored ids are re-read from the ledger: a deleted or
  now-ineligible id is **dropped with a log line**, not failed.
- Eligible: resource kind `runtime` or `harness`, `status=active` with an ARN, a runtime's
  protocol `http` or `a2a` (an MCP server is not an agent), inbound auth not JWT.
- When `per_agent_execution_roles` is False, Delegation is refused with a 422. The shared role
  has no Registry grant, and adding one would widen every agent (Q12).

**Step 1: Write the failing tests** (row helper mirrors `tests/test_strands_builder_sb2.py::_agent_row`)

```python
"""Delegation allow-list resolution and the shared-role refusal."""

import pytest

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import project_context
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from app.services import delegation
from tests.conftest import TEST_PROJECT
from tests.test_project_scope import _project

RT = "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/spec_ab12cd-XyZ0123456"
HA = "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/hr_ab12cd-Qwe0123456"


def _row(name, *, project=TEST_PROJECT, **fields) -> str:
    base = {"workspace_id": DEFAULT_WORKSPACE_ID, "name": name, "method": "zip_runtime",
            "status": "active", "arn": RT, "spec": {"protocol": "http"},
            "inbound_auth_mode": "iam"}
    db = SessionLocal()
    try:
        with project_context(project):
            row = Agent(**{**base, **fields})
            db.add(row)
            db.commit()
            return row.id
    finally:
        db.close()


def _spec(*ids) -> AgentSpec:
    return AgentSpec(name="router", method="zip_runtime", system_prompt="r", model_id="m",
                     delegation={"allow": [{"agent_id": i} for i in ids]})


def _resolve(spec, *, agent_id=None, drop=False, log=None):
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            return delegation.resolve_allow(db, spec, agent_id=agent_id,
                                            workspace_id=DEFAULT_WORKSPACE_ID,
                                            drop_ineligible=drop, log=log)
    finally:
        db.close()


def test_resolution_fills_kind_and_arn_and_replaces_forged_ones():
    rt = _row("spec-rt")
    ha = _row("spec-ha", method="harness", arn=HA)
    spec = AgentSpec(**{**_spec(rt, ha).model_dump(),
                        "delegation": {"allow": [{"agent_id": rt, "arn": HA}, {"agent_id": ha}]}})
    assert _resolve(spec) == [{"agent_id": rt, "kind": "runtime", "arn": RT},
                              {"agent_id": ha, "kind": "harness", "arn": HA}]


@pytest.mark.parametrize("fields,reason", [
    ({"status": "draft", "arn": None}, "not_deployed"),
    ({"spec": {"protocol": "mcp"}}, "protocol"),
    ({"inbound_auth_mode": "jwt", "inbound_auth_config": {"mode": "jwt"}}, "jwt_inbound"),
])
def test_ineligible_is_422_on_save_and_dropped_on_deploy(fields, reason):
    target = _row(f"x-{reason}", **fields)
    with pytest.raises(AppError) as err:
        _resolve(_spec(target))
    assert err.value.code == f"delegation.{reason}" and err.value.status_code == 422
    lines: list[str] = []
    assert _resolve(_spec(target), drop=True, log=lines.append) == []
    assert reason in lines[0]


def test_self_foreign_project_and_missing():
    own = _row("own")
    with pytest.raises(AppError, match="itself"):
        _resolve(_spec(own), agent_id=own)
    _project("alpha")
    theirs = _row("theirs", project="alpha")
    with pytest.raises(NotFoundError):
        _resolve(_spec(theirs))
    with pytest.raises(NotFoundError):
        _resolve(_spec("missing"))
    lines: list[str] = []
    assert _resolve(_spec("missing"), drop=True, log=lines.append) == []


def test_shared_role_mode_refuses(monkeypatch):
    monkeypatch.setattr(get_settings(), "per_agent_execution_roles", False)
    with pytest.raises(AppError) as err:
        delegation.refuse_shared_role(_spec())
    assert err.value.code == "delegation.shared_role" and err.value.status_code == 422
    delegation.refuse_shared_role(AgentSpec(name="p", method="zip_runtime",
                                            system_prompt="r", model_id="m"))  # no-op
```

**Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_delegation_resolve.py -q`
Expected: FAIL (`app.services.delegation` missing).

**Step 3: Implement `backend/app/services/delegation.py`**

```python
"""Delegation (GLOSSARY.md; ADR-0002): the server-owned facts of a spec's allow-list,
and the deploy-time environment a delegating runtime reads.

``resolve_allow`` runs on save (``routers/agents.py``, strict: 404 / 422) and again in
the deploy's generate stage (lenient: a deleted or now-ineligible agent is dropped with
a log line). Only agents of the current project resolve: discovery is project-scoped,
so an allow-listed agent of another project could never be offered anyway."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError, NotFoundError
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from app.services import invoke_access

_MESSAGES = {
    "not_deployed": "it is not deployed",
    "not_agent": "only AgentCore Runtime and Harness agents can be delegated to",
    "protocol": "an MCP server is a tool server, not an agent",
    "jwt_inbound": "it accepts JWT bearer tokens only, and the delegating agent signs with IAM",
}


def eligibility(row: Agent) -> str | None:
    kind = invoke_access.resource_kind(row)
    if kind not in ("runtime", "harness"):
        return "not_agent"
    if row.status != "active" or not row.arn:
        return "not_deployed"
    if kind == "runtime" and ((row.spec or {}).get("protocol") or "http") not in ("http", "a2a"):
        return "protocol"
    if invoke_access.mode_of(row) == "jwt":
        return "jwt_inbound"
    return None


def resolve_allow(
    db: Session, spec: AgentSpec, *, agent_id: str | None, workspace_id: str | None,
    drop_ineligible: bool = False, log: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    if spec.delegation is None:
        return []
    out: list[dict[str, Any]] = []
    for ref in spec.delegation.allow:
        if agent_id and ref.agent_id == agent_id:
            raise AppError("delegation.self", "an agent cannot delegate to itself",
                           {"agent_id": ref.agent_id}, status_code=422)
        # the session is project-scoped: another project's agent reads as missing
        row = db.execute(select(Agent).where(Agent.id == ref.agent_id)).scalar_one_or_none()
        missing = (row is None or row.status == "deleted"
                   or (workspace_id and row.workspace_id != workspace_id))
        reason = "missing" if missing else eligibility(row)
        if reason is None:
            out.append({"agent_id": row.id, "kind": invoke_access.resource_kind(row),
                        "arn": row.arn})
            continue
        if drop_ineligible:
            if log:
                log(f"delegation: allow-listed agent {ref.agent_id} dropped ({reason})")
            continue
        if reason == "missing":
            raise NotFoundError("delegation.not_found", f"agent {ref.agent_id!r} not found",
                                {"agent_id": ref.agent_id})
        raise AppError(f"delegation.{reason}",
                       f"agent {row.name!r} cannot be delegated to: {_MESSAGES[reason]}",
                       {"agent_id": row.id, "reason": reason}, status_code=422)
    return out


def resolved_spec(db: Session, spec: AgentSpec, **kw: Any) -> AgentSpec:
    """``spec`` with its allow-list resolved (the same object without Delegation)."""
    if spec.delegation is None:
        return spec
    allow = resolve_allow(db, spec, **kw)
    return AgentSpec(**{**spec.model_dump(), "delegation": {"allow": allow}})


def refuse_shared_role(spec: AgentSpec) -> None:
    if spec.delegation is not None and not get_settings().per_agent_execution_roles:
        raise AppError(
            "delegation.shared_role",
            "Delegation needs per-agent execution roles — the shared role has no Registry "
            "grant, and adding one would widen every agent",
            status_code=422,
        )
```

**Step 4: Wire the save and deploy paths**

- `routers/agents.py`, create (after `_resolve_agent_tools`, ~:457) and redeploy (~:1161):

  ```python
  delegation_service.refuse_shared_role(spec)
  for ref in (spec.delegation.allow if spec.delegation else []):
      if agent_access.agent_in(db, ws.id, ref.agent_id, viewer=viewer) is None:
          raise NotFoundError("delegation.not_found", f"agent {ref.agent_id!r} not found",
                              {"agent_id": ref.agent_id})
  spec = delegation_service.resolved_spec(db, spec, agent_id=<None | agent.id>,
                                          workspace_id=ws.id)
  ```

  Import as `from app.services import delegation as delegation_service`, because `delegation`
  is also a spec attribute name.
- `deployer/zip_runtime.py`: add `_resolve_delegation(agent, spec, log)`. It mirrors
  `_resolve_agent_tools` (:570) but calls
  `resolved_spec(db, spec, agent_id=agent.id, workspace_id=agent.workspace_id, drop_ineligible=True, log=log)`,
  writes `agent.spec["delegation"]` back when it changed, and is chained in `_stage_generate`:
  `_resolve_delegation(agent, _resolve_agent_tools(agent, …), ctx.log)`. It also calls
  `refuse_shared_role` and raises the `AppError` as `RuntimeError(str(err))`, so the
  stage fails readably.
- `deployer/container.py::_stage_generate`: the same call on `AgentSpec(**agent.spec)` before
  `_build_context`. The provision stage re-reads `agent.spec`, so the write-back matters.

Add a router test to `tests/test_delegation_resolve.py`. It POSTs `/api/agents` with
`delegation.allow=[{"agent_id": "nope"}]` and expects 404 `delegation.not_found` before any
AWS call (pattern: `tests/test_w11_sb2_wiring.py`).

**Step 5: Run tests**

Run: `uv run pytest tests/test_delegation_resolve.py tests/test_w11_sb2_wiring.py -q`
Expected: PASS.

**Step 6: Commit**

```bash
git add backend/app/services/delegation.py backend/app/routers/agents.py backend/app/deployer/zip_runtime.py backend/app/deployer/container.py backend/tests/test_delegation_resolve.py
git commit -m "feat(delegation): resolve the allow-list on save and deploy; refuse shared-role mode"
```

---

### Task 3: Card metadata — `launchpad.agent_id`, `launchpad.inbound`, `launchpad.runtime_user`

**Files:**
- Modify: `backend/app/services/agentcore/registry.py::build_a2a_card` (:127)
- Modify: `backend/app/services/registry_console.py::register_agent_record` (:93)
- Test: `backend/tests/test_delegation_card.py`

`agent_card_diff` ignores `metadata`, so these keys never read as live-card drift. Values are
strings, as the existing metadata values are.

**Step 1: Failing test**

```python
from app.services.agentcore import registry as reg


def test_card_carries_the_delegation_metadata():
    card = reg.build_a2a_card(name="hr", description="d", arn="arn:x", method="harness",
                              agent_id="a1b2", inbound="iam", runtime_user=True)
    meta = card["metadata"]
    assert meta["launchpad.agent_id"] == "a1b2"
    assert meta["launchpad.inbound"] == "iam"
    assert meta["launchpad.runtime_user"] == "true"


def test_older_callers_keep_their_metadata_shape():
    meta = reg.build_a2a_card(name="x", description="d", arn="a", method="zip_runtime")["metadata"]
    assert "launchpad.agent_id" not in meta and "launchpad.inbound" not in meta
```

Add a second test that stubs `registry_control_client` and `reg.upsert_record` (copy the
stubbing in `tests/test_registry_manage.py`). It runs `register_agent_record` on an `Agent` row
with `inbound_auth_mode="jwt"` and a gateway ToolRef in its spec, then asserts the card
handed to `upsert_record` carries `agent_id=row.id`, `inbound="jwt"`, `runtime_user="true"`.

**Step 2:** `uv run pytest tests/test_delegation_card.py -q` → FAIL (unexpected kwargs).

**Step 3: Implement**

`build_a2a_card` gains keyword-only `agent_id: str | None = None, inbound: str | None = None,
runtime_user: bool | None = None`. Each one is added only when given:

```python
    if agent_id:
        metadata["launchpad.agent_id"] = agent_id
    if inbound:
        metadata["launchpad.inbound"] = inbound
    if runtime_user is not None:
        metadata["launchpad.runtime_user"] = "true" if runtime_user else "false"
```

`register_agent_record` passes `agent_id=agent.id`, `inbound=invoke_access.mode_of(agent)`,
`runtime_user=gateway_support.runtime_user_id(spec) is not None`. Update the docstring:
these are hints except `agent_id` (ADR-0002).

**Step 4:** `uv run pytest tests/test_delegation_card.py tests/test_registry*.py -q` → PASS.

**Step 5: Commit**

```bash
git add backend/app/services/agentcore/registry.py backend/app/services/registry_console.py backend/tests/test_delegation_card.py
git commit -m "feat(registry): agent cards carry agent_id, inbound and runtime_user metadata"
```

---

### Task 4: The shared call core (and the Agent-tool fixes it brings)

Extract the SB-2 call functions into one template, used by Agent tools now and by Delegation
from Task 7.

The core has three behaviour changes, and Agent tools get them too:
1. **Qualifier probe.** Call `live` first, fall back to DEFAULT only on "no such endpoint",
   never cache. `AgentToolRef.qualifier` stays stored and displayed, but the code no longer
   reads it.
2. **Actor scoping.** The Specialist receives `<specialist_agent_id>__<human>`. The human is
   the received actor with this agent's own `<self_id>__` prefix stripped. `runtimeUserId`
   is the bare human.
3. **Harness Specialists** (`kind="harness"` → `InvokeHarness`). They are leaves: no depth
   is sent, because a Harness cannot delegate in v1.

**Files:**
- Create: `backend/app/templates/agent_call_support.py.tmpl`
- Create: `backend/app/templates/agent_call_support.py` (renderer)
- Modify: `backend/app/templates/strands_agent/builder_sb2.py.tmpl` (lines 22–25 and 241–365 move out; marker in their place)
- Modify: `backend/app/templates/strands_agent/builder.py::agent_tool_targets` (:187), `render_sb2_source` (:204)
- Modify: `backend/tests/test_strands_builder_sb2.py` (expectations at :396–:453)
- Regenerate: `backend/tests/fixtures/strands_builder_sb3/*` (they pin SB-2 specs)

**Step 1: Update the SB-2 tests first (they become the failing tests)**

In `test_agent_tools_join_the_default_tools_and_call_the_runtime`:
- `module.AGENT_TOOL_SPECS[0]` now has `"agent_id": "a1", "kind": "runtime", "arn": ARN`
  (`runtime_arn` is renamed to `arn` in the literal only, not in `AgentToolRef`).
- The first call goes to `qualifier == "live"`. Add a no-endpoint case: a `FakeRuntime` whose
  first `invoke_agent_runtime` raises the Task 0 error answers on the second call, which
  has **no** `qualifier` key.
- `call["runtimeUserId"] == "alice"` (bare human), and
  `json.loads(call["payload"])["actor_id"] == "a1__alice"`.
- Set `monkeypatch.setenv("LAUNCHPAD_AGENT_ID", "self1")` before `_load`. With
  `launchpad_turn_state({"actor_id": "self1__alice"}, "sess-1")` the Specialist still gets
  `a1__alice`.

Add `test_harness_specialist_is_called_through_invoke_harness`. It calls
`module.launchpad_invoke_agent({"name": "hr", "agent_id": "h1", "kind": "harness", "arn": HA, "protocol": "http", "runtime_user": False}, "leave?", {"session_id": "s", "actor_id": "bob", "depth": 0})`
with a fake client whose `invoke_harness` returns
`{"stream": [{"contentBlockDelta": {"delta": {"text": "25 days"}}}]}`. It asserts the reply is
`"25 days"`, the params carry `actorId == "h1__bob"` and `qualifier == "live"`, and there is
no depth anywhere.

**Step 2:** `uv run pytest tests/test_strands_builder_sb2.py -q` → FAIL.

**Step 3: Write `backend/app/templates/agent_call_support.py.tmpl`**

```python
# ── Agents calling agents: one call core (ADR-0001) ───────────────────────────────
# Shared by Agent tools (SB-2) and Delegation, in the Strands and the Claude Agent SDK
# templates. Module scope holds only stdlib and literals; boto3 is imported per call.
# A target: {"name", "agent_id", "kind": "runtime"|"harness", "arn",
#            "protocol": "http"|"a2a", "runtime_user": bool}
# A turn:   {"session_id", "actor_id" (as received), "depth"}
import hashlib
import uuid

AGENT_CALL_TIMEOUT_S = __LAUNCHPAD_AGENT_CALL_TIMEOUT__
# A → B → C: a chain of agents calling agents stops here (each hop sends its depth)
AGENT_TOOL_MAX_DEPTH = 3
AGENT_TOOL_RESULT_MAX_CHARS = 20000
LIVE_QUALIFIER = "live"
SELF_AGENT_ID = os.environ.get("LAUNCHPAD_AGENT_ID", "")
_ACTOR_SEP = "__"
# what InvokeAgentRuntime / InvokeHarness answer for a qualifier naming no endpoint
_NO_ENDPOINT_CODES = frozenset({"ResourceNotFoundException"})  # Task 0 settles this


def _launchpad_runtime_client() -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client(
        "bedrock-agentcore",
        region_name=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"),
        config=Config(read_timeout=AGENT_CALL_TIMEOUT_S, connect_timeout=10,
                      retries={"max_attempts": 2, "mode": "standard"}),
    )


def launchpad_human_actor(actor: str) -> str:
    """The person behind the actor this turn received (the platform sends
    ``<this agent>__<human>``; a direct caller may send the bare human)."""
    prefix = f"{SELF_AGENT_ID}{_ACTOR_SEP}" if SELF_AGENT_ID else ""
    return actor[len(prefix):] if prefix and actor.startswith(prefix) else actor


def launchpad_specialist_actor(human: str, agent_id: str) -> str:
    """The Specialist remembers under its own scope, as when the platform calls it."""
    return f"{agent_id}{_ACTOR_SEP}{human}" if agent_id else human


def _launchpad_agent_session(turn: dict[str, Any], target: dict[str, Any]) -> str:
    """Stable per (this session, that agent); 64 hex characters (the API needs ≥ 33)."""
    seed = f"{turn.get('session_id') or uuid.uuid4().hex}|{target['arn']}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _launchpad_no_such_endpoint(exc: Exception) -> bool:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code")
    return code in _NO_ENDPOINT_CODES


def _launchpad_with_live(call: Any) -> str:
    """``live`` first, DEFAULT only when the agent has no live endpoint. Never cached:
    a cached DEFAULT would outlive a later move to live and bypass the gate (ADR-0002)."""
    try:
        return call(LIVE_QUALIFIER)
    except Exception as exc:
        if not _launchpad_no_such_endpoint(exc):
            raise
    return call(None)


# (move _launchpad_sse_text, _launchpad_body_text, _launchpad_a2a_text here verbatim
#  from builder_sb2.py.tmpl lines 264–310)


def _launchpad_runtime_text(target, request, session, actor, human, depth, qualifier) -> str:
    if target["protocol"] == "a2a":
        payload: dict[str, Any] = {
            "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "message/send",
            "params": {"message": {
                "role": "user", "messageId": uuid.uuid4().hex, "contextId": session,
                "parts": [{"kind": "text", "text": request}],
            }},
        }
    else:
        payload = {"prompt": request, "actor_id": actor, "agent_tool_depth": depth + 1}
    params: dict[str, Any] = {"agentRuntimeArn": target["arn"], "runtimeSessionId": session,
                              "payload": json.dumps(payload).encode("utf-8")}
    if qualifier:
        params["qualifier"] = qualifier
    if target.get("runtime_user"):
        params["runtimeUserId"] = human[:1024]
    response = _launchpad_runtime_client().invoke_agent_runtime(**params)
    stream = response["response"]
    if "text/event-stream" in str(response.get("contentType", "")).lower():
        lines = [raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                 for raw in stream.iter_lines()]
        return _launchpad_sse_text(lines)
    raw = stream.read()
    try:
        body = json.loads(raw)
    except ValueError:
        body = raw.decode("utf-8", errors="replace")
    return _launchpad_a2a_text(body) if target["protocol"] == "a2a" else _launchpad_body_text(body)


def _launchpad_harness_text(target, request, session, actor, human, qualifier) -> str:
    params: dict[str, Any] = {
        "harnessArn": target["arn"], "runtimeSessionId": session, "actorId": actor,
        "messages": [{"role": "user", "content": [{"text": request}]}],
    }
    if qualifier:
        params["qualifier"] = qualifier
    if target.get("runtime_user"):
        params["runtimeUserId"] = human[:1024]
    parts: list[str] = []
    for event in _launchpad_runtime_client().invoke_harness(**params)["stream"]:
        if "runtimeClientError" in event or "internalServerException" in event:
            raise RuntimeError("the harness stream reported an error")
        text = event.get("contentBlockDelta", {}).get("delta", {}).get("text")
        if text:
            parts.append(text)
    return "".join(parts).strip()


def launchpad_invoke_agent(target: dict[str, Any], request: str, turn: dict[str, Any]) -> str:
    """One call of another agent, with this runtime's role. Errors become text."""
    depth = int(turn.get("depth") or 0)
    if depth + 1 >= AGENT_TOOL_MAX_DEPTH:
        return (f"refused: agents calling agents stops at depth {AGENT_TOOL_MAX_DEPTH} — "
                "answer without this agent")
    session = _launchpad_agent_session(turn, target)
    human = launchpad_human_actor(str(turn.get("actor_id") or "default"))
    actor = launchpad_specialist_actor(human, str(target.get("agent_id") or ""))
    try:
        if target.get("kind") == "harness":
            text = _launchpad_with_live(lambda q: _launchpad_harness_text(
                target, request, session, actor, human, q))
        else:
            text = _launchpad_with_live(lambda q: _launchpad_runtime_text(
                target, request, session, actor, human, depth, q))
    except Exception as exc:
        print(f"[launchpad-agent-call] {target['name']} failed: {type(exc).__name__}: {exc}",
              flush=True)
        return f"error: the agent {target['name']} could not be called ({type(exc).__name__})"
    return (text or "(the agent returned no text)")[:AGENT_TOOL_RESULT_MAX_CHARS]
```

`backend/app/templates/agent_call_support.py`:

```python
"""Renders the shared call core (ADR-0001) for the Strands and Claude SDK templates."""

from pathlib import Path

CALL_CORE_TEMPLATE = Path(__file__).with_name("agent_call_support.py.tmpl")
CALL_CORE_MARKER = "__LAUNCHPAD_AGENT_CALL_CORE__"
# a turn waits at most this long for another agent
AGENT_CALL_TIMEOUT_CEILING_S = 900


def render_call_core(timeout_seconds: int) -> str:
    return CALL_CORE_TEMPLATE.read_text(encoding="utf-8").replace(
        "__LAUNCHPAD_AGENT_CALL_TIMEOUT__",
        repr(min(timeout_seconds, AGENT_CALL_TIMEOUT_CEILING_S)))
```

**Step 4: Rewire SB-2**

- `builder_sb2.py.tmpl`: delete `AGENT_TOOL_TIMEOUT_S`, `AGENT_TOOL_MAX_DEPTH`,
  `AGENT_TOOL_RESULT_MAX_CHARS` (:22–25) and the block `_launchpad_runtime_client` …
  `launchpad_call_agent` (:241–365). Put one line `__LAUNCHPAD_AGENT_CALL_CORE__` where the
  block was, then:

  ```python
  def launchpad_call_agent(target: dict[str, Any], request: str) -> str:
      """An Agent tool's call: the shared core with this turn's state."""
      return launchpad_invoke_agent(target, request, _LAUNCHPAD_TURN.get())
  ```

- `builder.py::agent_tool_targets` emits
  `{"name", "description", "agent_id": ref.agent_id, "kind": "runtime", "arn": ref.runtime_arn, "protocol", "runtime_user"}`
  and drops `qualifier`. `render_sb2_source` drops the `__LAUNCHPAD_SB2_AGENT_TOOL_TIMEOUT__`
  replace and adds `.replace(CALL_CORE_MARKER, render_call_core(spec.timeout_seconds))`.
  Move the `AGENT_TOOL_TIMEOUT_CEILING_S` import so callers use the new constant.

**Step 5: Regenerate SB-3 fixtures and run**

```bash
uv run python -m tests.strands_builder_sb3_snapshots
uv run pytest tests/test_strands_builder_sb2.py tests/test_strands_builder_sb3.py tests/test_strands_builder.py -q
```

Expected: PASS. SB-1 fixtures (`tests/fixtures/strands_builder*`) are unchanged, because a spec
without SB-2 fields never renders SB-2 source. Check with `git status` that only `strands_builder_sb3/*` changed.

**Step 6: Commit**

```bash
git add backend/app/templates/agent_call_support.py.tmpl backend/app/templates/agent_call_support.py backend/app/templates/strands_agent/builder_sb2.py.tmpl backend/app/templates/strands_agent/builder.py backend/tests/test_strands_builder_sb2.py backend/tests/fixtures/strands_builder_sb3
git commit -m "refactor(agent-tools): one call core; probe live, scope the specialist actor, call harnesses"
```

---

### Task 5: IAM — per-agent grants, the project boundary, Agent-tool endpoints

**Files:**
- Modify: `backend/app/services/agent_iam.py` (`RoleContext` :76, `role_context` :108, `_agent_tool_statements` :489, `policy_document` :680)
- Modify: `backend/app/services/project_iam.py` (`BoundaryInputs` :89, `_Needs` :423, `inputs_for` :483, the boundary document builder)
- Test: `backend/tests/test_delegation_iam.py`; update `backend/tests/test_strands_builder_sb2.py::test_agent_tools_grant_exactly_their_runtimes`

**Step 1: Failing tests**

```python
from app.schemas.agent import AgentSpec
from app.services import agent_iam, project_iam

ACCT, REGION = "111122223333", "us-east-1"
REG = f"arn:aws:bedrock-agentcore:{REGION}:{ACCT}:registry/reg123456789"  # Task 0 confirms the shape
RT = f"arn:aws:bedrock-agentcore:{REGION}:{ACCT}:runtime/spec_ab12cd-XyZ0123456"
HA = f"arn:aws:bedrock-agentcore:{REGION}:{ACCT}:harness/hr_ab12cd-Qwe0123456"


def _ctx(**over):
    return agent_iam.RoleContext(account_id=ACCT, region=REGION, artifacts_bucket="b",
                                 ecr_repo_arn="arn:aws:ecr:x", registry_arn=REG, **over)


def _spec(allow=()):
    return AgentSpec(name="router", method="zip_runtime", system_prompt="r", model_id="m",
                     delegation={"allow": list(allow)})


def _sids(spec, ctx=None):
    return {s["Sid"]: s for s in agent_iam.policy_document(spec, ctx or _ctx())["Statement"]
            if s.get("Sid", "").startswith("Delegation")}


def test_empty_allow_list_grants_the_account_families():
    s = _sids(_spec())
    assert s["DelegationDiscover"]["Action"] == ["agent-registry:SearchDiscoverableRegistryRecords"]
    assert s["DelegationDiscover"]["Resource"] == [REG]
    assert s["DelegationInvokeRuntimes"]["Resource"] == [
        f"arn:aws:bedrock-agentcore:{REGION}:{ACCT}:runtime/*"]
    assert "bedrock-agentcore:InvokeAgentRuntimeForUser" in s["DelegationInvokeRuntimes"]["Action"]
    assert s["DelegationInvokeHarnesses"]["Resource"] == [
        f"arn:aws:bedrock-agentcore:{REGION}:{ACCT}:harness/*"]


def test_allow_list_grants_exact_arns_of_this_account_only():
    s = _sids(_spec([{"agent_id": "a", "kind": "runtime", "arn": RT},
                     {"agent_id": "b", "kind": "harness", "arn": HA},
                     {"agent_id": "c", "kind": "runtime",
                      "arn": "arn:aws:bedrock-agentcore:us-east-1:999988887777:runtime/x"}]))
    assert s["DelegationInvokeRuntimes"]["Resource"] == [RT, f"{RT}/runtime-endpoint/*"]
    assert s["DelegationInvokeHarnesses"]["Resource"] == [HA, f"{HA}/harness-endpoint/*"]
    assert "bedrock-agentcore:InvokeAgentRuntime" in s["DelegationInvokeHarnesses"]["Action"]


def test_no_statements_without_delegation():
    plain = AgentSpec(name="p", method="zip_runtime", system_prompt="r", model_id="m")
    assert _sids(plain) == {}


def test_boundary_adds_discover_and_tagged_harness_only_for_a_delegating_project():
    inp = project_iam.BoundaryInputs(project_id="p1", account_id=ACCT, region=REGION,
                                     registry_arn=REG, delegation=True)
    doc = project_iam.boundary_policy_document(inp)  # use the module's real builder name
    sids = {s.get("Sid") for s in doc["Statement"]}
    assert {"DelegationDiscover", "DelegationHarnessTagged"} <= sids
    off = project_iam.boundary_policy_document(
        project_iam.BoundaryInputs(project_id="p1", account_id=ACCT, region=REGION))
    assert not {s.get("Sid") for s in off["Statement"]} & {"DelegationDiscover",
                                                         "DelegationHarnessTagged"}
```

In `test_agent_tools_grant_exactly_their_runtimes`, the expected `AgentToolsInvoke` resources
become `ARN, ARN/runtime-endpoint/DEFAULT, ARN/runtime-endpoint/live` for **every** ref,
because the code now probes both (Task 4).

**Step 2:** `uv run pytest tests/test_delegation_iam.py tests/test_strands_builder_sb2.py -q` → FAIL.

**Step 3: Implement**

- `RoleContext`: `registry_arn: str = ""`. `role_context` sets `registry_arn=resources.get("registry_arn", "")`.
- `_agent_tool_statements.resources`: `arns |= {ref.runtime_arn, f"{ref.runtime_arn}/runtime-endpoint/DEFAULT", f"{ref.runtime_arn}/runtime-endpoint/live"}`.
- New `_delegation_statements(spec, ctx)`, called in `policy_document` right after `_agent_tool_statements`:

```python
def _delegation_statements(spec: AgentSpec, ctx: RoleContext) -> list[dict[str, Any]]:
    """Delegation (ADR-0002): search this workspace's Registry, invoke the Specialists.
    An empty allow-list means any agent of this account and region (discovery decides);
    a non-empty one grants exactly the resolved ARNs (server-owned, services.delegation)."""
    if spec.delegation is None:
        return []
    acct = f"arn:{ctx.partition}:bedrock-agentcore:{ctx.region}:{ctx.account_id}"
    out: list[dict[str, Any]] = []
    if ctx.registry_arn:
        out.append({"Sid": "DelegationDiscover", "Effect": "Allow",
                    "Action": ["agent-registry:SearchDiscoverableRegistryRecords"],
                    "Resource": [ctx.registry_arn]})
    if spec.delegation.allow:
        mine = [a for a in spec.delegation.allow if a.arn and a.arn.startswith(f"{acct}:")]
        runtimes = sorted({r for a in mine if a.kind == "runtime"
                           for r in (a.arn, f"{a.arn}/runtime-endpoint/*")})
        harnesses = sorted({r for a in mine if a.kind == "harness"
                            for r in (a.arn, f"{a.arn}/harness-endpoint/*")})
    else:
        runtimes, harnesses = [f"{acct}:runtime/*"], [f"{acct}:harness/*"]
    if runtimes:
        out.append({"Sid": "DelegationInvokeRuntimes", "Effect": "Allow",
                    "Action": ["bedrock-agentcore:InvokeAgentRuntime",
                               "bedrock-agentcore:InvokeAgentRuntimeForUser"],
                    "Resource": runtimes})
    if harnesses:
        # InvokeHarness has the dependent action InvokeAgentRuntime on the harness (spike)
        out.append({"Sid": "DelegationInvokeHarnesses", "Effect": "Allow",
                    "Action": ["bedrock-agentcore:InvokeHarness",
                               "bedrock-agentcore:InvokeAgentRuntime",
                               "bedrock-agentcore:InvokeAgentRuntimeForUser"],
                    "Resource": harnesses})
    return out
```

- `project_iam`: `BoundaryInputs` gains `registry_arn: str = ""` and `delegation: bool = False`.
  `_Needs.add_spec` sets `self.delegation = True` when `getattr(spec, "delegation", None) is not None`.
  `inputs_for` passes `registry_arn=resources.get("registry_arn", "")` and `delegation=needs.delegation`.
  The boundary document appends, only when `inp.delegation`:
  `{"Sid": "DelegationDiscover", … "Resource": [inp.registry_arn]}` (when set), and
  `{"Sid": "DelegationHarnessTagged", "Effect": "Allow", "Action": ["bedrock-agentcore:InvokeHarness"], "Resource": "*", "Condition": _tagged(pid)}`
  (its dependent `InvokeAgentRuntime` is already in `ProjectTagged`).
  Runtimes are already covered by `ProjectTagged` (`InvokeAgentRuntime` + `ForUser`).
  Add a `# TO VERIFY` note that Harness honours `aws:ResourceTag`, as the neighbouring rows have,
  and verify it in Task 17.

**Step 4:** `uv run pytest tests/test_delegation_iam.py tests/test_strands_builder_sb2.py tests/test_agent_iam_policy.py tests/test_project*iam*.py -q` → PASS.

**Step 5: Commit**

```bash
git add backend/app/services/agent_iam.py backend/app/services/project_iam.py backend/tests/test_delegation_iam.py backend/tests/test_strands_builder_sb2.py
git commit -m "feat(delegation): per-agent grants and project boundary; agent tools grant both endpoints"
```

---

### Task 6: Runtime environment

**Files:**
- Modify: `backend/app/deployer/environment.py::runtime_environment` (:35)
- Test: `backend/tests/test_runtime_environment.py` (add cases)

Values:
- `LAUNCHPAD_AGENT_ID` for any spec with `agent_tools` or `delegation`. Actor scoping and
  self-exclusion need it, and it is already set for `as_user`.
- `LAUNCHPAD_REGISTRY_ID`: `resources["registry_id"]`, for a delegating spec only.
- `LAUNCHPAD_DELEGATION_PROJECT`: `current_project()` when
  `project_telemetry.attributed(current_project())`, else `""`. Discovery matches it against
  the card's `launchpad.project`.

**Step 1: Failing tests**

```python
def test_delegation_env(monkeypatch):
    spec = AgentSpec(name="r", method="zip_runtime", system_prompt="r", model_id="m",
                     delegation={})
    env = runtime_environment(spec, {"registry_id": "reg123456789"}, agent_id="ag1")
    assert env["LAUNCHPAD_AGENT_ID"] == "ag1"
    assert env["LAUNCHPAD_REGISTRY_ID"] == "reg123456789"
    assert env["LAUNCHPAD_DELEGATION_PROJECT"] == ""


def test_plain_spec_gets_none_of_them():
    spec = AgentSpec(name="p", method="zip_runtime", system_prompt="r", model_id="m")
    env = runtime_environment(spec, {"registry_id": "reg123456789"}, agent_id="ag1")
    assert not {"LAUNCHPAD_AGENT_ID", "LAUNCHPAD_REGISTRY_ID",
                "LAUNCHPAD_DELEGATION_PROJECT"} & set(env)
```

Add an isolated-project case. Under `project_context("p1")`, monkeypatch
`project_telemetry.attributed` to True and expect `LAUNCHPAD_DELEGATION_PROJECT == "p1"`.

**Step 2:** run → FAIL. **Step 3:** implement, after the `uses_as_user` block:

```python
    if (spec.delegation is not None or spec.agent_tools) and agent_id:
        environment[ENV_AGENT_ID] = agent_id
    if spec.delegation is not None:
        from app.services import project_telemetry

        environment["LAUNCHPAD_REGISTRY_ID"] = str(resources.get("registry_id") or "")
        pid = current_project()
        environment["LAUNCHPAD_DELEGATION_PROJECT"] = (
            pid if pid and project_telemetry.attributed(pid) else "")
```

**Step 4:** `uv run pytest tests/test_runtime_environment.py -q` → PASS. Then run the full gate:
`make verify` → green (end of PR-1).

**Step 5: Commit**

```bash
git add backend/app/deployer/environment.py backend/tests/test_runtime_environment.py
git commit -m "feat(delegation): runtime env carries agent id, registry id and discovery project"
```

---

# PR-2 — Strands delegators

### Task 7: Delegation tools in the Strands template

Two new templates:
- `templates/delegation_support.py.tmpl`: card parsing, the offer filter, discover, delegate.
  Shared with the container template (Task 9). It works on a **state dict**
  `{"trace": [...], "hits": {name: card}}` and a **turn dict**, and needs the call core.
- `templates/strands_agent/builder_delegation.py.tmpl`: Strands glue. It follows the SB-2
  source and wraps three SB functions in SB-2's own wrapping style
  (`_launchpad_sb1_builder_kwargs = launchpad_builder_kwargs`).

For the Strands tools, the turn's state is a mutable dict created in the turn hook. The tools
are built per turn in `launchpad_builder_kwargs` (which `build_agent` calls inside the turn),
closing over that dict, so no ContextVar has to survive Strands' tool threads.

**Files:**
- Create: `backend/app/templates/delegation_support.py.tmpl`, `backend/app/templates/delegation_support.py`
- Create: `backend/app/templates/strands_agent/builder_delegation.py.tmpl`
- Modify: `backend/app/templates/strands_agent/builder.py` (`uses_builder` :83, `uses_sb2` :87, `render_builder_source` :114)
- Modify: `backend/app/templates/strands_agent/__init__.py::render_main_py` (system prompt :105)
- Test: `backend/tests/test_delegation_strands.py`

**Step 1: Failing tests** (reuse `_load`, `_drain`, `FakeRuntime`, `SSE`, `ToolModel` by
importing them from `tests.test_strands_builder_sb2`)

```python
"""Delegation in the Strands template: discovery filter, routing, trace, defaults."""

import json

from app.schemas.agent import AgentSpec
from app.templates.strands_agent import render_main_py
from tests.test_strands_builder_sb2 import SSE, FakeRuntime, ToolModel, _drain, _load

RT = "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/faq_ab12cd-XyZ0123456"
URL = ("https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/"
       "arn%3Aaws%3Abedrock-agentcore%3Aus-east-1%3A111122223333%3Aruntime%2Ffaq_ab12cd-XyZ0123456"
       "/invocations/")


def _spec(**over):
    return AgentSpec(**{"name": "router", "method": "zip_runtime", "system_prompt": "Route.",
                        "model_id": "m", "delegation": {}, **over})


def _record(name, *, agent_id="faq1", status="APPROVED", project=None, inbound="iam",
            transport="agentcore-http", method="zip_runtime", url=URL):
    meta = {"launchpad.method": method, "launchpad.transport": transport,
            "launchpad.inbound": inbound}
    if agent_id:
        meta["launchpad.agent_id"] = agent_id
    if project:
        meta["launchpad.project"] = project
    card = {"name": name, "description": f"{name} desk", "url": url,
            "skills": [{"name": "faq", "description": "refunds", "tags": ["support"]}],
            "metadata": meta}
    return {"name": name, "recordType": "AGENT", "status": status,
            "descriptors": {"a2aAgentCard": {"data": json.dumps(card)}}}


class FakeRegistry:
    def __init__(self, records):
        self.records, self.calls = records, []

    def search_discoverable_registry_records(self, **params):
        self.calls.append(params)
        return {"registryRecords": self.records}


def _module(tmp_path, monkeypatch, spec=None, stem="deleg"):
    monkeypatch.setenv("LAUNCHPAD_AGENT_ID", "self1")
    monkeypatch.setenv("LAUNCHPAD_REGISTRY_ID", "reg123456789")
    monkeypatch.setenv("LAUNCHPAD_DELEGATION_PROJECT", "")
    return _load(spec or _spec(), tmp_path, monkeypatch, stem)


def test_offer_filter_fails_closed_and_scopes(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch)
    offered = [m.launchpad_parse_card(r) for r in [
        _record("faq"),
        _record("legacy", agent_id=None),             # no agent_id → never offered
        _record("me", agent_id="self1"),              # self
        _record("other-proj", project="p9"),          # another project
        _record("jwt-only", inbound="jwt"),           # cannot be signed for
        _record("draft", status="DRAFT"),
        {**_record("mcp"), "recordType": "MCP"},
    ]]
    names = [c["name"] for c in offered if c and m.launchpad_card_offered(c)]
    assert names == ["faq"]


def test_allow_list_narrows(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, _spec(delegation={"allow": [{"agent_id": "hr1"}]}),
                stem="deleg_allow")
    assert not m.launchpad_card_offered(m.launchpad_parse_card(_record("faq")))
    assert m.launchpad_card_offered(m.launchpad_parse_card(_record("hr", agent_id="hr1")))


def test_only_delegation_tools_when_nothing_else(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_tools")
    m.launchpad_turn_state({"actor_id": "self1__river"}, "s1")
    agent = m.build_agent("self1__river", "s1")
    assert sorted(agent.tool_registry.registry) == ["call_agent", "discover_agents"]
    hybrid = _module(tmp_path, monkeypatch, _spec(toolkits=["hr_assistant"]), stem="deleg_hy")
    hybrid.launchpad_turn_state({}, "s")
    assert {"call_agent", "discover_agents"} < set(hybrid.build_agent("u", "s").tool_registry.registry)


def test_discover_then_call_traces_both_stages(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_route")
    registry = FakeRegistry([_record("faq")])
    runtime = FakeRuntime("text/event-stream", SSE)
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    monkeypatch.setattr(m, "_launchpad_runtime_client", lambda: runtime)
    model = ToolModel("discover_agents", {"query": "refunds"})
    monkeypatch.setattr(m, "build_model", lambda: model)
    state = m.launchpad_new_delegation_state()
    hits = json.loads(m.launchpad_discover(state, "refunds"))
    assert [h["name"] for h in hits] == ["faq"] and "arn" not in hits[0]
    turn = {"session_id": "s1", "actor_id": "self1__river", "depth": 0}
    reply = m.launchpad_delegate(state, turn, "faq", "refund policy?", "faq card matches")
    assert reply == "Paris is sunny."
    call = runtime.calls[0]
    assert json.loads(call["payload"])["actor_id"] == "faq1__river"
    assert [e["stage"] for e in state["trace"]] == ["discover", "invoke"]
    assert state["trace"][1]["target"] == "faq" and state["trace"][1]["reason"]
    assert m.launchpad_delegate(state, turn, "nobody", "x", "y").startswith("unknown agent")


def test_trace_rides_the_complete_event(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_turn")
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([_record("faq")]))
    monkeypatch.setattr(m, "build_model", lambda: ToolModel("discover_agents", {"query": "q"}))
    out = _drain(m.invoke({"prompt": "refunds?", "actor_id": "self1__river"}))
    assert out[-1]["event"] == "complete"
    assert out[-1]["delegation_trace"][0]["stage"] == "discover"


def test_prompt_section_and_plain_specs_unchanged():
    assert "discover_agents" in render_main_py(_spec())
    plain = AgentSpec(name="p", method="zip_runtime", system_prompt="r", model_id="m")
    assert "discover_agents" not in render_main_py(plain)
```

**Step 2:** `uv run pytest tests/test_delegation_strands.py -q` → FAIL.

**Step 3: Write `backend/app/templates/delegation_support.py.tmpl`**

```python
# ── Delegation (GLOSSARY.md; ADR-0002): discover APPROVED Agent cards, hand over ──
DELEGATION: dict[str, Any] = __LAUNCHPAD_DELEGATION__
REGISTRY_ID = os.environ.get("LAUNCHPAD_REGISTRY_ID", "")
DELEGATION_PROJECT = os.environ.get("LAUNCHPAD_DELEGATION_PROJECT", "")
DELEGATION_ALLOW = frozenset(DELEGATION.get("allow") or [])
DELEGATION_MAX_HITS = 8


def launchpad_new_delegation_state() -> dict[str, Any]:
    return {"trace": [], "hits": {}}


def _launchpad_registry_client() -> Any:
    import boto3

    return boto3.client(
        "agent-registry",
        region_name=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"))


def launchpad_arn_from_url(url: str) -> str:
    """Card url → ARN: a data-plane invocations URL (url-encoded ARN) or a plain ARN."""
    from urllib.parse import unquote

    if url.startswith("arn:"):
        return url
    if "/runtimes/" in url:
        return unquote(url.split("/runtimes/", 1)[1].split("/", 1)[0])
    return ""


def launchpad_parse_card(record: dict[str, Any]) -> dict[str, Any] | None:
    """A search hit → a routing card, or None when it is not an APPROVED agent card."""
    if record.get("recordType") != "AGENT" or record.get("status") != "APPROVED":
        return None
    try:
        card = json.loads(record["descriptors"]["a2aAgentCard"]["data"])
    except Exception:
        return None
    meta = card.get("metadata") or {}
    transport = str(meta.get("launchpad.transport") or "agentcore-http")
    return {
        "name": str(card.get("name") or record.get("name") or ""),
        "agent_id": str(meta.get("launchpad.agent_id") or ""),
        "description": str(card.get("description") or "")[:300],
        "skills": [{"name": str(s.get("name") or ""),
                    "description": str(s.get("description") or "")[:200],
                    "tags": list(s.get("tags") or [])}
                   for s in card.get("skills") or [] if isinstance(s, dict)],
        "transport": transport,
        "kind": "harness" if meta.get("launchpad.method") == "harness" else "runtime",
        "arn": launchpad_arn_from_url(str(card.get("url") or "")),
        "protocol": "a2a" if transport == "a2a-jsonrpc" else "http",
        "runtime_user": meta.get("launchpad.runtime_user") == "true",
        "inbound": str(meta.get("launchpad.inbound") or "iam"),
        "project": str(meta.get("launchpad.project") or ""),
    }


def launchpad_card_offered(card: dict[str, Any] | None) -> bool:
    """What the model may see (ADR-0002): has an agent id (fail closed), not this
    agent, same project scope, signable with IAM, inside the allow-list."""
    if not card or not card["agent_id"] or not card["arn"]:
        return False
    if card["agent_id"] == SELF_AGENT_ID or card["project"] != DELEGATION_PROJECT:
        return False
    if card["inbound"] == "jwt":
        return False
    return not DELEGATION_ALLOW or card["agent_id"] in DELEGATION_ALLOW


def _launchpad_public_card(card: dict[str, Any]) -> dict[str, Any]:
    return {k: card[k] for k in ("name", "description", "skills", "transport")}


def launchpad_discover(state: dict[str, Any], query: str) -> str:
    try:
        records = _launchpad_registry_client().search_discoverable_registry_records(
            registryIds=[REGISTRY_ID], searchQuery=query[:900] or "specialist",
            maxResults=20).get("registryRecords", [])
    except Exception as exc:
        print(f"[launchpad-delegation] discover failed: {type(exc).__name__}: {exc}", flush=True)
        state["trace"].append({"stage": "discover", "query": query, "hits": [],
                               "error": type(exc).__name__})
        return f"error: the agent registry could not be searched ({type(exc).__name__})"
    hits = [c for c in map(launchpad_parse_card, records) if launchpad_card_offered(c)]
    hits = hits[:DELEGATION_MAX_HITS]
    state["hits"].update({c["name"]: c for c in hits})
    public = [_launchpad_public_card(c) for c in hits]
    state["trace"].append({"stage": "discover", "query": query, "hits": public})
    return json.dumps(public, ensure_ascii=False)


def launchpad_delegate(state: dict[str, Any], turn: dict[str, Any], agent_name: str,
                       message: str, reason: str) -> str:
    card = state["hits"].get(agent_name)
    if card is None:
        return f"unknown agent '{agent_name}' — call discover_agents first and use a name it returned"
    answer = launchpad_invoke_agent(card, message, turn)
    state["trace"].append({
        "stage": "invoke", "target": agent_name, "transport": card["transport"],
        "reason": reason[:300], "request_excerpt": message[:300],
        "response_excerpt": answer[:400],
    })
    return answer


DISCOVER_AGENTS_DOC = (
    "Search the agent registry for published specialist agents whose skills match the "
    "query. Call this before call_agent. Returns a JSON list of agent cards: name, "
    "description, skills, transport.")
CALL_AGENT_DOC = (
    "Hand a complete, self-contained message to a specialist found by discover_agents and "
    "return its reply. agent_name must be a name discover_agents returned; reason is one "
    "sentence on why this specialist fits.")
```

`backend/app/templates/delegation_support.py`:

```python
"""Renders the Delegation source (shared by the Strands and Claude SDK templates) and
the system-prompt section both append (Q6: the platform only explains the tools)."""

from pathlib import Path

from app.schemas.agent import AgentSpec
from app.templates.agent_call_support import CALL_CORE_MARKER, render_call_core

DELEGATION_TEMPLATE = Path(__file__).with_name("delegation_support.py.tmpl")
DELEGATION_PROMPT_SECTION = (
    "\n\nYou can delegate to other agents. Call discover_agents with a short topical "
    "query to find specialists, then call_agent with the exact name of one of them, the "
    "complete question and one sentence on why you chose it. Delegate only what your own "
    "tools cannot answer. If no specialist fits, say so instead of guessing.")


def delegation_literal(spec: AgentSpec) -> dict:
    return {"allow": [a.agent_id for a in spec.delegation.allow]} if spec.delegation else {}


def render_delegation_support(spec: AgentSpec, *, with_call_core: bool) -> str:
    """The support block; ``with_call_core`` prepends the core when nothing else
    (SB-2 in the Strands template) already rendered it."""
    source = DELEGATION_TEMPLATE.read_text(encoding="utf-8").replace(
        "__LAUNCHPAD_DELEGATION__", repr(delegation_literal(spec)))
    if with_call_core:
        source = render_call_core(spec.timeout_seconds) + "\n\n" + source
    return source


def delegation_prompt_section(spec: AgentSpec) -> str:
    return DELEGATION_PROMPT_SECTION if spec.delegation is not None else ""


__all__ = ["CALL_CORE_MARKER", "render_delegation_support", "delegation_prompt_section"]
```

**Step 4: Write `backend/app/templates/strands_agent/builder_delegation.py.tmpl`**

```python
# ── Delegation glue for Strands (after the SB-2 source) ───────────────────────────
_LAUNCHPAD_DELEGATION_STATE: ContextVar[dict[str, Any]] = ContextVar(
    "launchpad_delegation_state", default={})

_launchpad_sb2_turn_state = launchpad_turn_state


def launchpad_turn_state(payload: dict[str, Any], session_id: str) -> None:  # noqa: F811
    _launchpad_sb2_turn_state(payload, session_id)
    _LAUNCHPAD_DELEGATION_STATE.set(launchpad_new_delegation_state())


def _launchpad_delegation_tools(state: dict[str, Any], turn: dict[str, Any]) -> list:
    def discover_agents(query: str) -> str:
        return launchpad_discover(state, query)

    def call_agent(agent_name: str, message: str, reason: str) -> str:
        return launchpad_delegate(state, turn, agent_name, message, reason)

    discover_agents.__doc__ = DISCOVER_AGENTS_DOC + "\n\nArgs:\n    query: A short topical query."
    call_agent.__doc__ = (CALL_AGENT_DOC + "\n\nArgs:\n    agent_name: A discovered card name."
                          "\n    message: The complete question.\n    reason: Why this one.")
    return [tool(discover_agents), tool(call_agent)]


_launchpad_sb2_builder_kwargs = launchpad_builder_kwargs


def launchpad_builder_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:  # noqa: F811
    """SB-2's options, then the delegation tools of this turn. With nothing else
    chosen the template's calculator / clock fallback is dropped: a routing agent
    is not tool-less (Q15)."""
    kwargs = _launchpad_sb2_builder_kwargs(kwargs)
    tools = list(kwargs.get("tools") or [])
    if not TOOLKIT_TOOLS and not STRANDS_TOOLS:
        tools = [t for t in tools if t is not calculator and t is not current_utc_time]
    state = _LAUNCHPAD_DELEGATION_STATE.get() or launchpad_new_delegation_state()
    kwargs["tools"] = tools + _launchpad_delegation_tools(state, _LAUNCHPAD_TURN.get())
    return kwargs


_launchpad_sb1_complete_event = launchpad_complete_event


def launchpad_complete_event(result: Any) -> dict[str, Any]:  # noqa: F811
    event = _launchpad_sb1_complete_event(result)
    trace = (_LAUNCHPAD_DELEGATION_STATE.get() or {}).get("trace")
    if trace:
        event["delegation_trace"] = list(trace)
    return event
```

**Step 5: Wire the renderer**

- `builder.py`:
  - `uses_builder(spec)` returns `… or spec.delegation is not None`, so builder mode renders
    the SB-1 source, the turn hook and the `complete` line.
  - `uses_sb2(spec)` returns `… or spec.delegation is not None`: SB-2 provides
    `_LAUNCHPAD_TURN`, `launchpad_turn_state` and the call core.
  - `render_builder_source`, after the SB-2 block:

    ```python
    if spec.delegation is not None:
        source += "\n\n" + render_delegation_support(spec, with_call_core=False)
        source += "\n\n" + DELEGATION_GLUE_TEMPLATE.read_text(encoding="utf-8")
    ```

    `DELEGATION_GLUE_TEMPLATE = Path(__file__).with_name("builder_delegation.py.tmpl")`.
  - `check_builder_fields` stays as it is: `delegation` is not an SB field, so the
    container is not refused there.
- `__init__.py::render_main_py`: `system_prompt = spec.system_prompt + kb_prompt_section(kbs) + delegation_prompt_section(spec)`.

**Step 6: Run**

```bash
uv run pytest tests/test_delegation_strands.py tests/test_strands_builder*.py -q
```

Expected: PASS. All three fixture suites are unchanged (no fixture spec has `delegation`).

**Step 7: Commit**

```bash
git add backend/app/templates/delegation_support.py.tmpl backend/app/templates/delegation_support.py backend/app/templates/strands_agent/builder_delegation.py.tmpl backend/app/templates/strands_agent/builder.py backend/app/templates/strands_agent/__init__.py backend/tests/test_delegation_strands.py
git commit -m "feat(delegation): discover_agents + call_agent in the Strands template"
```

---

### Task 8: Carry `delegation_trace` through the invoke chain (not to the chat stream)

**Files:**
- Modify: `backend/app/services/agentcore/runtime.py` (`complete` branch ~:771; normalized loop ~:1004; `invoke_runtime_text` ~:1191)
- Modify: `backend/app/services/chat.py` (event loop ~:406)
- Test: `backend/tests/test_delegation_trace_chain.py`

The `/v1` stream contract (`docs/api.md`) gains no event: `chat_stream` drops
`delegation_trace`. Only the synchronous result carries it, as `result["delegation_trace"]`.

**Step 1: Failing tests**

```python
import json

from app.services.agentcore import runtime


class _Stream:
    def __init__(self, body):
        self.body = body

    def iter_lines(self):
        return iter(self.body.splitlines())

    def read(self):
        return self.body


class _Client:
    def __init__(self, body):
        self.body = body

    def invoke_agent_runtime(self, **_):
        return {"contentType": "text/event-stream", "response": _Stream(self.body)}


TRACE = [{"stage": "discover", "query": "q", "hits": []}]
BODY = (b'data: {"event": "delta", "text": "hi"}\n\n'
        b'data: ' + json.dumps({"event": "complete", "result": "hi",
                                "delegation_trace": TRACE}).encode() + b'\n\n')


def test_invoke_runtime_text_returns_the_trace():
    out = runtime.invoke_runtime_text(_Client(BODY), "arn:x", "q", session_id="s" * 40)
    assert out["text"] == "hi" and out["delegation_trace"] == TRACE


def test_chat_stream_never_forwards_it():
    from app.services import chat

    # _status_events (chat.py ~:380) wraps every chat stream; check its signature before use
    events = list(chat._status_events(iter([
        {"event": "delta", "data": {"text": "hi"}},
        {"event": "delegation_trace", "data": {"trace": TRACE}},
    ])))
    assert all(e["event"] != "delegation_trace" for e in events)
```

**Step 2:** run → FAIL.

**Step 3: Implement**

- `runtime.py` `kind == "complete"`: `if isinstance(payload.get("delegation_trace"), list): data["delegation_trace"] = payload["delegation_trace"]`.
- Normalized loop, after the `structured` re-emit: `if "delegation_trace" in event["data"]: yield {"event": "delegation_trace", "data": {"trace": event["data"]["delegation_trace"]}}`.
- `invoke_runtime_text`: collect `trace = event["data"]["trace"]` on that event, and set
  `result["delegation_trace"] = trace` when it is non-empty. Update the docstring.
- `chat.py` event loop: `if kind == "delegation_trace": continue` before any other branch,
  with a comment that `/v1` and the console keep their documented events.

**Step 4:** `uv run pytest tests/test_delegation_trace_chain.py tests/test_chat*.py -q` → PASS.
Then `make verify` → green (end of PR-2).

**Step 5: Commit**

```bash
git add backend/app/services/agentcore/runtime.py backend/app/services/chat.py backend/tests/test_delegation_trace_chain.py
git commit -m "feat(delegation): delegation_trace reaches invoke results, never the chat stream"
```

---

# PR-3 — Claude Agent SDK (container) delegators

### Task 9: Delegation tools in the container template

Same support block (`render_delegation_support(spec, with_call_core=True)`, because the
container has no SB-2). The tools are an in-process SDK MCP server built **per turn**,
closing over that turn's state, as the KB server pattern does (`_kb_mcp_servers`,
`main.py.tmpl:421`). The turn's depth now comes from the payload.

**Files:**
- Modify: `backend/app/templates/claude_sdk_agent/main.py.tmpl` (`build_options` :435, `_query_messages` :522, `_query_events` :534, `_invocation_events` :606, `invoke` :626)
- Modify: `backend/app/templates/claude_sdk_agent/__init__.py::render_main_py`
- Create: `backend/app/templates/claude_sdk_agent/delegation_glue.py.tmpl` (the container glue block below)
- Create: `backend/app/templates/feature_lines.py` (`_feature_line` moved out of `strands_agent/__init__.py`)
- Modify: `backend/app/templates/claude_sdk_agent/requirements.txt` (add `boto3>=1.43.66,<2`, which has the `agent-registry` client)
- Test: `backend/tests/test_delegation_container.py`; extend `tests/test_claude_sdk_template.py::test_container_requirements_pin_drifting_deps` if it enumerates pins

**Step 1: Failing tests** (load the rendered module the way `rendered_kb_module` does in
`tests/test_claude_sdk_template.py:224`)

```python
from app.schemas.agent import AgentSpec
from app.templates.claude_sdk_agent import render_main_py


def _spec(**over):
    return AgentSpec(**{"name": "router", "method": "container", "system_prompt": "Route.",
                        "delegation": {}, **over})


def test_render_allows_and_includes_the_delegation_server():
    src = render_main_py(_spec())
    assert "mcp__launchpad_delegation" in src and "def launchpad_discover" in src
    assert "def launchpad_invoke_agent" in src  # the call core rides along
    compile(src, "main.py", "exec")


def test_plain_container_renders_without_it():
    src = render_main_py(AgentSpec(name="p", method="container", system_prompt="r"))
    assert "launchpad_delegation" not in src and "launchpad_invoke_agent" not in src
    compile(src, "main.py", "exec")


def test_turn_servers_and_trace(rendered_delegation_module):
    m = rendered_delegation_module  # fixture: render _spec(), exec with SDK stubs
    turn = m._new_turn({"actor_id": "self1__river", "agent_tool_depth": 1}, "s1")
    assert turn["depth"] == 1 and turn["session_id"] == "s1"
    servers = m._turn_mcp_servers(turn)
    assert list(servers) == ["launchpad_delegation"]
    turn["delegation"]["trace"].append({"stage": "discover", "query": "q", "hits": []})
    assert m._turn_complete_extras(turn) == {"delegation_trace": turn["delegation"]["trace"]}
```

**Step 2:** `uv run pytest tests/test_delegation_container.py -q` → FAIL.

**Step 3: Template changes (`main.py.tmpl`)**

- After the KB tools, add a feature line `__LAUNCHPAD_DELEGATION_SOURCE__`. The renderer
  replaces it with the support block plus the container glue below, or removes the whole line.
- Turn helpers. These are always present and inert without Delegation:

```python
def _new_turn(payload: dict[str, Any], session_id: str) -> dict[str, Any]:
    try:
        depth = max(0, int(payload.get("agent_tool_depth") or 0))
    except (TypeError, ValueError):
        depth = 0
    return {"session_id": session_id, "actor_id": str(payload.get("actor_id", "")).strip(),
            "depth": depth}


def _turn_mcp_servers(turn: dict[str, Any] | None) -> dict[str, Any]:
    """Per-turn in-process MCP servers (Delegation's, when the spec has it)."""
    build = globals().get("_delegation_mcp_servers")
    return build(turn) if build and turn is not None else {}


def _turn_complete_extras(turn: dict[str, Any] | None) -> dict[str, Any]:
    trace = ((turn or {}).get("delegation") or {}).get("trace")
    return {"delegation_trace": list(trace)} if trace else {}
```

- Container glue (rendered into the feature line, after the support block):

```python
DELEGATION_MCP_SERVER = "launchpad_delegation"


def _delegation_mcp_servers(turn: dict[str, Any]) -> dict[str, Any]:
    state = launchpad_new_delegation_state()
    turn["delegation"] = state

    @tool("discover_agents", DISCOVER_AGENTS_DOC, {"query": str})
    async def discover_agents(args: dict[str, Any]) -> dict[str, Any]:
        text = await asyncio.to_thread(launchpad_discover, state, str(args.get("query", "")))
        return {"content": [{"type": "text", "text": text}]}

    @tool("call_agent", CALL_AGENT_DOC, {"agent_name": str, "message": str, "reason": str})
    async def call_agent(args: dict[str, Any]) -> dict[str, Any]:
        text = await asyncio.to_thread(
            launchpad_delegate, state, turn, str(args.get("agent_name", "")),
            str(args.get("message", "")), str(args.get("reason", "")))
        return {"content": [{"type": "text", "text": text}]}

    return {DELEGATION_MCP_SERVER: create_sdk_mcp_server(
        name=DELEGATION_MCP_SERVER, tools=[discover_agents, call_agent])}
```

- Thread `turn`:
  - `invoke` builds `turn = _new_turn(payload, session_id)` and passes it to
    `_invocation_events(…, turn=turn)` → `_query_events(…, turn=turn)` →
    `_query_messages(…, turn=turn)` → `build_options(memory, text_prompt, turn=turn)`.
  - In `build_options`: `mcp_servers = {**MCP_SERVERS, **_kb_mcp_servers(), **_turn_mcp_servers(turn)}`.
  - The final event becomes
    `{"event": "complete", "result": outcome.result, "usage": outcome.usage, **_turn_complete_extras(turn)}`.
  - Every new parameter defaults to `None`, so `run_query` and existing callers keep working.

**Step 4: Renderer (`claude_sdk_agent/__init__.py`)**

```python
from app.templates.delegation_support import delegation_prompt_section, render_delegation_support

DELEGATION_GLUE = TEMPLATE_DIR / "delegation_glue.py.tmpl"   # holds the glue block above
DELEGATION_MARKER = "__LAUNCHPAD_DELEGATION_SOURCE__"
...
    if spec.delegation is not None:
        allowed.append("mcp__launchpad_delegation")
    delegation_source = (
        render_delegation_support(spec, with_call_core=True) + "\n\n"
        + DELEGATION_GLUE.read_text(encoding="utf-8")
        if spec.delegation is not None else "")
    source = _feature_line(source, DELEGATION_MARKER, delegation_source)  # reuse strands_agent's helper
```

The system prompt gets `+ delegation_prompt_section(spec)`. Move `_feature_line` into a tiny
shared module (`app/templates/feature_lines.py`), importing it from both renderers, rather
than importing a private helper across packages.

**Step 5:** `uv run pytest tests/test_delegation_container.py tests/test_claude_sdk_template.py -q` → PASS.
Then `make verify` → green (end of PR-3).

**Step 6: Commit**

```bash
git add backend/app/templates/claude_sdk_agent backend/app/templates/feature_lines.py backend/app/templates/strands_agent/__init__.py backend/tests/test_delegation_container.py backend/tests/test_claude_sdk_template.py
git commit -m "feat(delegation): discover_agents + call_agent in the Claude Agent SDK template"
```

---

# PR-4 — Demo route, Routing-agent template, V2 + V3 UI, front-desk migration

### Task 10: The A2A demo route goes through the invoke chain

Today `POST /api/registry/a2a-demo` (`routers/registry.py:115`) signs `InvokeAgentRuntime`
itself, **on DEFAULT**, bypassing `production_endpoint`, and it JSON-parses a body that
generated agents send as SSE. Now that the trace rides `complete` (Task 8), the route
calls `invoke_agent_text` like every other entrance. That gives it the gate qualifier, the
runtime user and the JWT/IAM dispatch.

**Files:**
- Modify: `backend/app/routers/registry.py` (`A2ADemoRequest` :33, `a2a_demo` :115–178)
- Modify: `backend/tests/test_a2a_demo.py` (replace the endpoint tests; delete the sample-helper tests, because the sample goes in Task 14)
- Check: `backend/app/core/route_policy.py` and `backend/app/core/billing_policy.py:316` keep their rows (the path and method are unchanged)

**Step 1: Rewrite the endpoint tests**

```python
def _mk_agent(**kw) -> str:  # as before, but a delegating spec by default
    ...  spec={"system_prompt": "s", "protocol": "http", "delegation": {"allow": []}} ...


def test_demo_returns_answer_and_trace_through_the_invoke_chain(client, monkeypatch):
    from app.routers import registry as registry_router

    seen = {}

    def fake_invoke(agent, prompt, **kw):
        seen.update(kw, prompt=prompt, agent=agent.id)
        return {"text": "[via faq] 30 days.", "session_id": "s" * 40,
                "delegation_trace": [{"stage": "discover", "query": "refunds", "hits": []}]}

    monkeypatch.setattr(registry_router, "invoke_agent_text", fake_invoke)
    agent_id = _mk_agent()
    res = client.post("/api/registry/a2a-demo", json={"agent_id": agent_id, "question": "refund?"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["answer"].startswith("[via faq]") and body["trace"][0]["stage"] == "discover"
    assert seen["prompt"] == "refund?" and seen["actor_id"].endswith("__a2a-demo")


def test_demo_refuses_agents_without_delegation(client):
    plain = _mk_agent(name="plain", spec={"system_prompt": "s"})
    res = client.post("/api/registry/a2a-demo", json={"agent_id": plain, "question": "q"})
    assert res.status_code == 400 and res.json()["code"] == "registry.a2a_demo_unsupported"
```

Keep `test_a2a_demo_refuses_an_agent_from_another_workspace` as it is. Delete
`test_a2a_demo_rejects_missing_or_harness_agents`'s harness half: a Harness cannot carry
Delegation, so the spec check now covers it. Delete the JWT 409 expectation as well, because
`invoke_agent_text` dispatches JWT agents itself.

**Step 2:** `uv run pytest tests/test_a2a_demo.py -q` → FAIL.

**Step 3: Implement**

```python
@router.post("/a2a-demo")
def a2a_demo(req: A2ADemoRequest, ws: WorkspaceScope = Depends(require_workspace),
             viewer: Viewer = Depends(require_viewer)) -> dict[str, Any]:
    """Ask a delegating agent and return {answer, trace}: the turn's delegation_trace
    (DISCOVER / INVOKE stage records) from the ordinary invoke chain, so the gate's
    `live` endpoint, the runtime user and the inbound mode apply as for any caller."""
    db = SessionLocal()
    try:
        agent = agent_in(db, ws.id, req.agent_id, viewer=viewer)
        if agent is None or agent.status != "active":
            raise AppError("registry.a2a_demo_agent", "agent not found or not active",
                           status_code=404)
        if not (agent.spec or {}).get("delegation"):
            raise AppError("registry.a2a_demo_unsupported",
                           "the demo drives agents that delegate to other agents",
                           status_code=400)
        db.expunge(agent)
    finally:
        db.close()
    started = time.monotonic()
    result = invoke_agent_text(agent, req.question, actor_id=scoped_actor(agent.id, "a2a-demo"),
                               workspace=ws.context)
    return {"answer": str(result.get("text", "")),
            "trace": result.get("delegation_trace") or [],
            "session_id": result.get("session_id"),
            "latency_ms": int((time.monotonic() - started) * 1000)}
```

Import `invoke_agent_text` at module level, so the test can monkeypatch it, and import
`scoped_actor` as well. Before relying on `db.expunge`, check how `routers/agents.py` hands
an `Agent` to `invoke_agent_text` and copy that pattern.

**Step 4:** `uv run pytest tests/test_a2a_demo.py tests/test_route_policy.py -q` → PASS.

**Step 5: Commit**

```bash
git add backend/app/routers/registry.py backend/tests/test_a2a_demo.py
git commit -m "fix(registry): A2A demo invokes through the shared chain and reads delegation_trace"
```

---

### Task 11: The Routing-agent scenario template + frontend types

**Files:**
- Modify: `backend/app/services/agent_templates.py` (`AgentTemplate` :26, `TEMPLATES`)
- Modify: `frontend/src/lib/api.ts` (`AgentTemplateInfo` :5469, `AgentSpecInput` :1064 / `StoredAgentSpec` in `lib/agent-spec.ts:697`, `AgentInfo` :79 untouched)
- Test: `backend/tests/test_agent_templates.py` (find the existing file with `grep -l agent_templates backend/tests`)

**Step 1: Failing backend test**

```python
from app.schemas.agent import AgentSpec
from app.services.agent_templates import TEMPLATES, template_catalogue  # use the real list fn


def test_routing_agent_template_builds_a_delegating_strands_spec():
    t = next(t for t in TEMPLATES if t.key == "routing-agent")
    assert t.method == "zip_runtime" and t.delegation and not t.toolkits
    assert "[via" in t.system_prompt and "discover_agents" in t.system_prompt
    AgentSpec(name="router", method=t.method, system_prompt=t.system_prompt, model_id="m",
              delegation={})  # validates
    assert any(row["key"] == "routing-agent" and row["delegation"] for row in template_catalogue())
```

**Step 2:** run → FAIL. **Step 3:** implement:

```python
    # Delegation on (GLOSSARY.md): the Routing agent preset (Q15)
    delegation: bool = False
```

```python
    AgentTemplate(
        key="routing-agent",
        label_key="templates.routingAgent.label",
        description_key="templates.routingAgent.desc",
        method="zip_runtime",
        system_prompt=(
            "You are a routing agent with no business knowledge of your own. For every "
            "question, call discover_agents with a short topical query, pick the specialist "
            "whose card best matches, and hand the question over with call_agent, giving "
            "your reason. Answer from the specialist's reply and open your answer with "
            "'[via <specialist name>]'. If no specialist fits, say so honestly and give only "
            "generic guidance — never invent domain answers."
        ),
        delegation=True,
        sample_questions=("What is our refund policy?", "How many vacation days do I get?"),
        tags=("routing", "a2a"),
    ),
```

`api.ts`: `AgentTemplateInfo.delegation: boolean`. Add the spec types:

```ts
export interface DelegationAllowRef { agent_id: string; kind?: "runtime" | "harness" | null; arn?: string | null }
export interface DelegationSpec { allow: DelegationAllowRef[] }
// AgentSpecInput / StoredAgentSpec:
delegation?: DelegationSpec | null;
```

**Step 4:** `uv run pytest tests/test_agent_templates.py -q` and `cd ../frontend && npx tsc --noEmit` → PASS.

**Step 5: Commit**

```bash
git add backend/app/services/agent_templates.py backend/tests/test_agent_templates.py frontend/src/lib/api.ts
git commit -m "feat(templates): Routing agent scenario template"
```

---

### Task 12: Form model + the V2 wizard toggle (serves V2 and V3: V3 hosts this wizard)

**Files:**
- Create: `frontend/src/lib/delegation.ts`, `frontend/src/lib/delegation.test.ts`
- Create: `frontend/src/v2/pages/agents/DelegationField.tsx`, `frontend/src/v2/pages/agents/delegation-field.test.tsx`
- Modify: `frontend/src/lib/agent-spec.ts` (`AgentForm` :472, `emptyAgentForm` :639, `formFromStoredSpec` :755, `buildOrdinarySpec` :1081, `REPUBLISH_CARRIED_FIELDS` :1193)
- Modify: `frontend/src/v2/pages/agents/MethodSections.tsx` (`StrandsToolsCard` :337, `ContainerToolsCard` :413)
- Modify: `frontend/src/v2/pages/agents/templateForms.ts::formFromTemplate`
- Modify: `frontend/src/v2/pages/agents/WizardReview.tsx` (zip_runtime :254, container :279)
- Modify: `frontend/src/locales/en/common.json`, `frontend/src/locales/zh-CN/common.json`

**Step 1: Failing pure tests (`lib/delegation.test.ts`)**

```ts
import { describe, expect, it } from "vitest";
import type { AgentInfo } from "./api";
import { delegationBlock, delegationFormFromSpec, delegationSpec, delegationSupported, isDelegating } from "./delegation";

const agent = (over: Partial<AgentInfo>): AgentInfo =>
  ({ id: "a1", name: "faq", method: "zip_runtime", status: "active", arn: "arn:rt", spec: {}, ...over }) as AgentInfo;

describe("delegation", () => {
  it("is supported on HTTP zip_runtime and container only", () => {
    expect(delegationSupported({ method: "zip_runtime", protocol: "http" })).toBe(true);
    expect(delegationSupported({ method: "container", protocol: "http" })).toBe(true);
    expect(delegationSupported({ method: "zip_runtime", protocol: "a2a" })).toBe(false);
    expect(delegationSupported({ method: "harness", protocol: "http" })).toBe(false);
  });
  it("builds the spec: undefined omits (carried on re-publish), null or unsupported sends null", () => {
    const base = { method: "zip_runtime", protocol: "http" } as const;
    expect(delegationSpec({ ...base, delegation: undefined })).toEqual({});
    expect(delegationSpec({ ...base, delegation: null })).toEqual({ delegation: null });
    expect(delegationSpec({ ...base, protocol: "a2a", delegation: { allow: [] } })).toEqual({ delegation: null });
    expect(delegationSpec({ ...base, delegation: { allow: [{ agentId: "a1", label: "FAQ" }] } }))
      .toEqual({ delegation: { allow: [{ agent_id: "a1" }] } });
  });
  it("round-trips a stored spec", () => {
    expect(delegationFormFromSpec(undefined)).toBeNull();
    expect(delegationFormFromSpec({ allow: [{ agent_id: "a1", arn: "x" }] })).toEqual({ allow: [{ agentId: "a1", label: "a1" }] });
  });
  it("mirrors the backend eligibility for allow-list candidates", () => {
    expect(delegationBlock(agent({}), "router")).toBeNull();
    expect(delegationBlock(agent({ method: "harness" }), "router")).toBeNull();
    expect(delegationBlock(agent({ name: "router" }), "router")).toBe("self");
    expect(delegationBlock(agent({ status: "failed" }), "router")).toBe("not_deployed");
    expect(delegationBlock(agent({ spec: { protocol: "mcp" } }), "router")).toBe("protocol");
    expect(delegationBlock(agent({ inbound_auth_mode: "jwt" }), "router")).toBe("jwt_inbound");
    expect(delegationBlock(agent({ method: "byoc" }), "router")).toBeNull(); // a runtime
  });
  it("tells a delegating agent", () => {
    expect(isDelegating(agent({ spec: { delegation: { allow: [] } } }))).toBe(true);
    expect(isDelegating(agent({ spec: {} }))).toBe(false);
  });
});
```

**Step 2:** `npx vitest run src/lib/delegation.test.ts` → FAIL.

**Step 3: Implement `lib/delegation.ts`**

```ts
import type { AgentInfo, DelegationSpec } from "./api";

/** Delegation (GLOSSARY.md): the wizard's form state. `undefined` on a form that does not
 *  own it (classic wizard) → the stored value is carried; `null` → off. */
export interface DelegationAllowRow { agentId: string; label: string }
export interface DelegationForm { allow: DelegationAllowRow[] }
export const MAX_DELEGATION_ALLOW = 20;

export const delegationSupported = (f: { method: string; protocol: string }) =>
  (f.method === "zip_runtime" || f.method === "container") && f.protocol === "http";

export function delegationSpec(f: { method: string; protocol: string; delegation?: DelegationForm | null }):
  { delegation?: DelegationSpec | null } {
  if (f.delegation === undefined) return {};
  if (!f.delegation || !delegationSupported(f)) return { delegation: null };
  return { delegation: { allow: f.delegation.allow.map((r) => ({ agent_id: r.agentId })) } };
}

export const delegationFormFromSpec = (spec: DelegationSpec | null | undefined): DelegationForm | null =>
  spec ? { allow: (spec.allow ?? []).map((a) => ({ agentId: a.agent_id, label: a.agent_id })) } : null;

const RUNTIME_METHODS = ["zip_runtime", "studio", "container", "byoc", "discovered_runtime"];
export type DelegationBlock = "self" | "not_agent" | "not_deployed" | "protocol" | "jwt_inbound";

/** Why an agent cannot go on the allow-list (backend `services.delegation.eligibility`). */
export function delegationBlock(agent: AgentInfo, selfName: string): DelegationBlock | null {
  if (selfName && agent.name === selfName) return "self";
  const harness = agent.method === "harness";
  if (!harness && !RUNTIME_METHODS.includes(agent.method)) return "not_agent";
  if (agent.status !== "active" || !agent.arn) return "not_deployed";
  const protocol = (agent.spec?.protocol as string | undefined) ?? "http";
  if (!harness && protocol !== "http" && protocol !== "a2a") return "protocol";
  if (agent.inbound_auth_mode === "jwt") return "jwt_inbound";
  return null;
}

export const isDelegating = (agent: AgentInfo) =>
  agent.status === "active" && Boolean((agent.spec as { delegation?: unknown } | undefined)?.delegation);
```

Check `agentToolBlock` (`lib/strands-builder.ts:422`) for the method spelled `"harness"` in
`AgentInfo.method`, then align.

**Step 4: Wire the form (`agent-spec.ts`)**

- `AgentForm`: `delegation?: DelegationForm | null;`, with the same doc comment shape as `contextLayer?`.
- `emptyAgentForm`: `delegation: null`. The V2 wizard owns the field, so it always states it.
- `formFromStoredSpec`: `delegation: delegationFormFromSpec(spec.delegation)`. Labels are filled
  in by the field once agents load.
- `buildOrdinarySpec`: `...delegationSpec({ method, protocol, delegation: form.delegation }),`
  next to `...contextLayerSpec(form),`.
- `REPUBLISH_CARRIED_FIELDS`: add `"delegation"`, with the comment "the classic wizard has no
  delegation input; the V2 form states it (null ⇒ off)".

Add to `lib/agent-spec.test.ts`:
- `buildAgentSpec` of a zip_runtime form with `delegation: {allow: []}` posts
  `delegation: {allow: []}`.
- A container form does the same.
- A harness form posts `delegation: null`.
- A classic re-publish (`delegation` undefined) carries a stored `delegation`.

**Step 5: Failing component test (`delegation-field.test.tsx`, style of `strands-sb2.test.tsx`)**

```tsx
import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";
import i18n from "../../../i18n";
import { emptyAgentForm } from "../../../lib/agent-spec";
import { DelegationFieldView } from "./DelegationField";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});

describe("DelegationFieldView", () => {
  it("is off by default, with no allow-list", () => {
    const html = renderToStaticMarkup(<DelegationFieldView form={emptyAgentForm("zip_runtime")} set={() => {}} candidates={[]} />);
    expect(html).toContain('data-testid="v2-delegation-toggle"');
    expect(html).not.toContain('data-testid="v2-delegation-allow"');
  });
  it("shows the allow-list and the empty-means-all hint when on", () => {
    const form = { ...emptyAgentForm("zip_runtime"), delegation: { allow: [] } };
    const html = renderToStaticMarkup(<DelegationFieldView form={form} set={() => {}} candidates={[]} />);
    expect(html).toContain('data-testid="v2-delegation-allow"');
    expect(html).toContain(i18n.t("delegation.allowAllHint"));
  });
});
```

**Step 6: Implement `DelegationField.tsx`**

- Export `DelegationFieldView({ form, set, candidates })`, which is pure, and `DelegationField(props: SectionProps)`.
  The second loads `useLoad(() => api.listAgents(), "delegation-candidates")` and passes
  `candidates = agents.filter((a) => delegationBlock(a, form.name) === null)`.
- The view renders a checkbox `data-testid="v2-delegation-toggle"`, labelled
  `delegation.label` with hint `delegation.hint`. Toggling sets `delegation` to `{ allow: [] }` or `null`.
- When on, it also renders the allow-list block `data-testid="v2-delegation-allow"`:
  - selected rows as chips with remove buttons;
  - a `Select` of the remaining candidates (`label: display_name || name · method`), which
    adds `{ agentId, label }`, capped at `MAX_DELEGATION_ALLOW`;
  - the hint `delegation.allowAllHint` when the list is empty.
- Once candidates load, it replaces id-only labels with the loaded names.
- It renders nothing when `!delegationSupported(form)`.
- Use the V2 kit (`Field`, `Select`, `Tag`, `Button` from `../../ui`), following
  `AgentToolsPanel` (`StrandsSections.tsx:346`).

Mount it in `StrandsToolsCard` (inside the HTTP branch, under `StrandsToolPicker`) and in
`ContainerToolsCard` (after `RemoteMcpField`).

**Step 7: Template + review**

- `templateForms.ts::formFromTemplate`: `delegation: template.delegation ? { allow: [] } : null`.
  Extend the existing formFromTemplate test: routing-agent → `delegation.allow == []`.
- `WizardReview.tsx`: in the zip_runtime and container branches, add a row
  `t("delegation.reviewLabel")`. Its value is `t("delegation.reviewAll")`, or the allow-list
  labels joined with " · ", or nothing when off.

**Step 8: i18n** (en + zh-CN, full-width punctuation in zh-CN)

| key | en | zh-CN |
|---|---|---|
| `delegation.label` | Delegate to other agents | 委派给其他 Agent |
| `delegation.hint` | At question time, finds published agents in the Registry and hands the question to the best match (A2A supported). | 运行时在注册中心发现已发布的 Agent，把问题转给最合适的一个（支持 A2A 协议）。 |
| `delegation.allowLabel` | Only these agents (optional) | 只委派给这些 Agent（可选） |
| `delegation.allowAllHint` | Empty: every published agent of this project can be chosen. | 留空：本项目所有已发布的 Agent 都可被选中。 |
| `delegation.add` | Add agent | 添加 Agent |
| `delegation.reviewLabel` | Delegation | 委派 |
| `delegation.reviewAll` | Any published agent | 任意已发布的 Agent |
| `delegation.block.*` (self, not_agent, not_deployed, protocol, jwt_inbound) | mirror `strandsBuilder.agents.block.*` | 同上 |
| `templates.routingAgent.label` | Routing agent | 路由 Agent |
| `templates.routingAgent.desc` | Has no domain knowledge: finds the right specialist agent in the Registry for every question. | 不带业务知识，每个问题都到注册中心找最合适的专家 Agent 来回答。 |
| `agentTools.group.delegation` | Delegation | 委派 |

**Step 9: Run**

```bash
npx vitest run src/lib/delegation.test.ts src/lib/agent-spec.test.ts src/v2/pages/agents
python3 ../scripts/i18n_check.py && python3 ../scripts/i18n_zh_punct.py --check
```

Expected: PASS.

**Step 10: Commit**

```bash
git add frontend/src/lib/delegation.ts frontend/src/lib/delegation.test.ts frontend/src/lib/agent-spec.ts frontend/src/lib/agent-spec.test.ts frontend/src/v2/pages/agents/DelegationField.tsx frontend/src/v2/pages/agents/delegation-field.test.tsx frontend/src/v2/pages/agents/MethodSections.tsx frontend/src/v2/pages/agents/templateForms.ts frontend/src/v2/pages/agents/WizardReview.tsx frontend/src/locales/en/common.json frontend/src/locales/zh-CN/common.json
git commit -m "feat(console): Delegate-to-other-agents toggle and allow-list in the V2 wizard"
```

---

### Task 13: Detail ToolsCard (V2 + V3), V3 launch page, A2A demo (V2 + classic)

**Files:**
- Modify: `frontend/src/lib/agent-tools.ts` (`ToolGroup` :24, `ToolsModel` :57, `ToolSpec` :85, `toolsModel()` :109, `items` :160) + `agent-tools.test.ts`
- Modify: `frontend/src/v2/pages/agents/ToolsCard.tsx` (`ToolsCardV2View` :52, after `toolkit` ~:155)
- Modify: `frontend/src/v3/pages/agent/ToolsCard.tsx` (`ToolsCardView` :73, after `toolkit` :233)
- Modify: `frontend/src/v3/pages/agent/tools-card.test.tsx` (covers both views)
- Modify: `frontend/src/v3/pages/Create.tsx` (only if non-Harness scenarios are filtered by an allow-list; see Step 4)
- Modify: `frontend/src/v2/pages/registry/A2ADemo.tsx` (:40–47), `frontend/src/pages/registry/A2ADemoView.tsx` (:56–73)
- Create: `frontend/src/v2/pages/registry/a2a-demo.test.tsx`

**Step 1: Failing tests**

`agent-tools.test.ts`:

```ts
it("lists delegation as its own group", () => {
  const model = toolsModel({ method: "zip_runtime", delegation: { allow: [{ agent_id: "a1" }] } } as never);
  expect(model.delegation).toEqual({ allow: ["a1"] });
  expect(model.count).toBeGreaterThan(0);
  expect(toolsModel({ method: "zip_runtime" } as never).delegation).toBeNull();
});
```

In `tools-card.test.tsx`, render both views with a delegating spec. Each should contain
`data-testid="tools-delegation"`, with the text `Any published agent` for an empty allow-list
and the agent ids for a non-empty one.

`a2a-demo.test.tsx` (pure helper, no fetch): export `demoCandidates(agents)` from `A2ADemo.tsx`
(`agents.filter(isDelegating)`) and test that a plain zip_runtime agent is excluded and a
container agent with `spec.delegation` is included.

**Step 2:** `npx vitest run src/lib/agent-tools.test.ts src/v3/pages/agent src/v2/pages/registry` → FAIL.

**Step 3: Implement**

- `agent-tools.ts`:
  - add `"delegation"` to `ToolGroup`, and `delegation: { allow: string[] } | null` to `ToolsModel`;
  - read `spec.delegation` in `toolsModel()`;
  - push one item `{ group: "delegation", name: allow.length ? allow.join(", ") : "*" }`,
    so count and diff include it.
- Both ToolsCards render the group with label `t("agentTools.group.delegation")`, value
  `t("delegation.reviewAll")` for `*`, otherwise the ids mapped to names where the card
  already has the agent list. If it has none, show the ids: mapping to names is cosmetic.
  `data-testid="tools-delegation"`.
- `A2ADemo.tsx`: `const eligible = demoCandidates(agents.data ?? [])`. The default is
  `eligible[0]`, so drop the `front-desk` name match. The `noAgents` copy now says to create
  a Routing agent; add `v2.registry.demo.noAgentsCta`, a link to
  `/v2/agents?view=new&scenario=routing-agent`.
- `A2ADemoView.tsx` (classic): the same filter via `isDelegating`. Keep its local fetch.

**Step 4: V3 launch page**

`v3/pages/Create.tsx` shows `api.agentTemplates()` scenarios and links non-Harness ones to
`/v2/agents?view=new&scenario=<key>` (:199). Confirm the routing-agent card shows up and
links there. If the page filters scenarios by key or tag, add `routing-agent`. Extend
`v3/pages/create/chooser-view.test.tsx` (or the Create test that renders scenarios) to assert
the link `scenario=routing-agent`. V3 Registry keeps linking `/v2/registry?view=a2a-demo`
(`v3/pages/Registry.tsx:151`): no change.

**Step 5: Run**

```bash
npx vitest run src/lib src/v2 src/v3 && npx tsc --noEmit && npm run lint
python3 ../scripts/i18n_check.py && python3 ../scripts/i18n_zh_punct.py --check
```

**Step 6: Commit**

```bash
git add frontend/src/lib/agent-tools.ts frontend/src/lib/agent-tools.test.ts frontend/src/v2/pages/agents/ToolsCard.tsx frontend/src/v3/pages/agent/ToolsCard.tsx frontend/src/v3/pages/agent/tools-card.test.tsx frontend/src/v3/pages/Create.tsx frontend/src/v3/pages/create frontend/src/v2/pages/registry/A2ADemo.tsx frontend/src/v2/pages/registry/a2a-demo.test.tsx frontend/src/pages/registry/A2ADemoView.tsx frontend/src/locales/en/common.json frontend/src/locales/zh-CN/common.json
git commit -m "feat(console): delegation on the V2/V3 detail cards, V3 launch page and A2A demo"
```

---

### Task 14: front-desk becomes a Routing agent

**Files:**
- Modify: `backend/scripts/deploy_frontdesk_agent.py`
- Delete: `backend/samples/frontdesk_agent/main.py` (and the directory)
- Modify: `backend/tests/test_a2a_demo.py` (remove `SAMPLE` and the sample-helper tests, :87–183, if Task 10 left any)
- Grep: `rg -n "frontdesk_agent|samples/frontdesk" --glob '!vendor*'` must return only docs updated in Task 16

**Step 1: Rewrite the script**

- Drop `ensure_iam` and `SAMPLE`. Per-agent roles grant what the spec needs (Task 5).
- Build the spec from the Routing-agent template, so it never drifts from the console:

```python
    tpl = next(t for t in TEMPLATES if t.key == "routing-agent")
    spec = {
        "name": args.name,
        "method": "zip_runtime",
        "model_id": args.model,
        "system_prompt": tpl.system_prompt,
        "delegation": {"allow": []},
        "memory": {"short_term": True, "long_term": False},
    }
```

- Keep the create-or-redeploy and polling loop as they are.
- Update the module docstring: "equivalent to the console's Routing-agent template".

**Step 2: Verify**

`uv run ruff check scripts/deploy_frontdesk_agent.py && uv run pytest tests/test_a2a_demo.py -q` → PASS.
Then run `make verify` → green (end of PR-4).

**Step 3: Commit**

```bash
git rm -r backend/samples/frontdesk_agent
git add backend/scripts/deploy_frontdesk_agent.py backend/tests/test_a2a_demo.py
git commit -m "chore(a2a-demo): front-desk is a console-equivalent Routing agent"
```

**Rollout note (in the PR body):** on every environment, right after this PR is deployed,
run `uv run python scripts/deploy_frontdesk_agent.py --api <api>` and re-approve its Registry
record. The old code-bundle front-desk is no longer accepted by the demo route.

---

# PR-5 — Backfill, docs, real-AWS verification

### Task 15: Card backfill across all workspaces (admin-run, status-preserving)

**Files:**
- Modify: `backend/app/services/registry_console.py` (new `refresh_agent_cards(db, workspace, *, dry_run, log)`)
- Modify: `backend/scripts/refresh_a2a_cards.py` (loop all workspaces; `--workspace <id>` to narrow; `--dry-run`)
- Test: `backend/tests/test_refresh_agent_cards.py`

**Step 1: Failing test**

Stub `registry_control_client`, `reg.find_record`, `register_agent_record`,
`reg.wait_record_settled`, `reg.approve_record` and `reg.get_record`. Assert:
- an APPROVED record that settles at DRAFT is re-approved;
- a DRAFT one is left as DRAFT;
- `dry_run=True` makes no write call;
- agents of another workspace are not touched.

**Step 2:** run → FAIL.

**Step 3: Implement**

- Move the loop body of `refresh_a2a_cards.py` (:52–75) into `refresh_agent_cards`, filtering
  `Agent.workspace_id == workspace.id, Agent.status == "active"`. Run it under
  `project_context(None)`, so isolated projects' agents are included.
- Use the real `Agent` row, not the hand-built copy, so `inbound_auth_mode`, `spec` and
  `project_id` reach the card.
- The script iterates `db.query(Workspace)` with `workspace_context(row)`, skipping workspaces
  without `resources.registry_id`.

**Step 4:** `uv run pytest tests/test_refresh_agent_cards.py -q` → PASS.

**Step 5: Commit**

```bash
git add backend/app/services/registry_console.py backend/scripts/refresh_a2a_cards.py backend/tests/test_refresh_agent_cards.py
git commit -m "feat(registry): admin card refresh covers every workspace and keeps approval"
```

---

### Task 16: Docs

**Files** (stage each path explicitly, never `docs/`):
- `docs/architecture.md` + `docs/architecture.zh-CN.md`. Add a "Delegation" subsection near
  Registry / Agent tools covering: the capability, discovery scope (ADR-0002), the shared call
  core (ADR-0001), the qualifier probe, actor scoping, IAM, the trace path, and cost
  attribution (Q16).
- `docs/api.md` + `docs/api.zh-CN.md`: the `delegation` spec field. The `/v1` stream is unchanged.
- `docs/api.md` / `docs/api.zh-CN.md` A2A-demo row (~:2775 / ~:2001): it still says "front-desk … with SigV4" and lists the removed 409/502 codes. Rewrite it: the route invokes through the shared chain, needs an agent with Delegation, and the trace is empty for canary-routed or screened turns.
- `docs/a2a-demo.md`: the cast now names `front-desk` as a Routing agent created from the
  template (console or script). Add the Registry card backfill command. Governance is
  unchanged: REJECT and re-APPROVE.
- `CLAUDE.md` + `AGENTS.md` (mirror test!) only if a load-bearing pattern changed. Add one bullet:
  "Agents calling agents share one call core (`templates/agent_call_support.py.tmpl`):
  probe `live`, scope the Specialist actor; never call another agent from new code paths
  without it."
- `GLOSSARY.md`, `docs/adr/0001-*`, `docs/adr/0002-*` were written during the grilling. Commit them here.

```bash
git add GLOSSARY.md docs/adr/0001-delegation-and-agent-tools-share-one-call-core.md docs/adr/0002-delegation-discovery-is-project-scoped-and-fails-closed.md docs/architecture.md docs/architecture.zh-CN.md docs/api.md docs/api.zh-CN.md docs/a2a-demo.md docs/plans/2026-12-01-delegation.md
uv run --project backend pytest backend/tests/test_agents_md_mirror.py -q   # only if CLAUDE.md changed
git commit -m "docs(delegation): architecture, API, demo walkthrough, glossary and ADRs"
```

---

### Task 17: Real-AWS verification on dev (dev first, then prod — user rule)

Run the stack (`./start.py`), then check each item in the browser (V2 and V3) and on the API:

1. **Create**:
   - V3 launch page → Routing agent → lands in the V2 wizard with Delegation on and no
     calculator/clock in the tool list.
   - Deploy it.
   - Its execution role carries `DelegationDiscover` / `DelegationInvokeRuntimes` / `DelegationInvokeHarnesses`.
2. **Cards**:
   - Run `uv run python scripts/refresh_a2a_cards.py --dry-run`, then for real.
   - `aurora-faq-a2a`, `hr-assistant` and `aurora-support` show `launchpad.agent_id` and stay APPROVED.
3. **Demo**:
   - A2A DEMO with the new agent: the refund question routes to `aurora-faq-a2a`
     (`a2a-jsonrpc`), and the vacation question routes to `hr-assistant` (Harness).
   - Each shows four stages and `[via …]`.
4. **Gate**:
   - Migrate one Specialist to `live` with a candidate on DEFAULT that answers differently.
     The router reaches the `live` answer.
   - An ungated Specialist answers via the DEFAULT fallback.
5. **Memory**: a long-term fact told through the router lands in the Specialist's
   `<specialist>__<human>` namespace (Memory page), not the router's.
6. **Governance**: REJECT `aurora-faq-a2a` → not discovered. APPROVE → back.
7. **Scope**:
   - In an isolated project, a router does not discover a default-project agent.
   - A container router (method `container`) passes items 3 and 6.
8. **Hop limit**: router → router → router; the third hop answers
   "refused: agents calling agents stops at depth 3".
9. **Boundary tags (isolated project)**:
   - `InvokeHarness` honours `aws:ResourceTag/launchpad:project` (the `DelegationHarnessTagged` ceiling).
   - A runtime's auto-created DEFAULT endpoint carries the project tag; if it doesn't, `ProjectTagged` denies DEFAULT calls inside an isolated project.
10. **Agent tools regression**: an existing SB-2 agent tool still answers, and its Specialist's
   memory is now under the Specialist's scope.

Record findings in memory: a `delegation-live-facts` file, linked to
[[agentcore-api-shape-lookup]]. Afterwards, do one prod update following
`docs/agent-runbook-prod.md`, then run the front-desk script on prod.

---

## Spike findings

Settled 2026-12-01 on dev (434444145045 / us-west-2), `scripts/e2e_delegation_probe.py`:

(The script has since been removed; the findings stand.)

- `InvokeAgentRuntime(qualifier="live")` on a runtime without that endpoint →
  `ResourceNotFoundException`, message "No endpoint or agent found with qualifier 'live' for agent '<arn>'".
  DEFAULT answers. `_NO_ENDPOINT_CODES = {"ResourceNotFoundException"}` stands.
- `InvokeHarness(qualifier="live")` on a harness without that endpoint → `ResourceNotFoundException`,
  message "Harness not found." (the same code as a deleted harness: the DEFAULT retry then fails too,
  and that error is surfaced). DEFAULT answers.
- Service Authorization Reference: `InvokeHarness` authorizes on `harness*` **and** `harness-endpoint*`
  (`arn:…:harness/<id>/harness-endpoint/<name>`), with **dependent action `bedrock-agentcore:InvokeAgentRuntime`**
  (the Harness devguide says the same: InvokeHarness needs both actions on the harness ARN).
  `InvokeAgentRuntime` authorizes on `runtime*` + `runtime-endpoint*` (`…:runtime/<id>/runtime-endpoint/<name>`).
- `agent-registry:SearchDiscoverableRegistryRecords` is authorized at the **registry** level only
  (record-level Allow/Deny is ignored). The registry ARN is `arn:aws:agent-registry:<region>:<acct>:registry/<id>`
  (`resources["registry_arn"]`).
- Dev has no agent with `endpoint_mode=live`: the `live` happy path is verified in Task 17.

## Task 17 results (dev, 2026-12-02)

Throwaway backend on :8011 from this branch, over a copy of the dev ledger.
`refresh_a2a_cards.py --only-status APPROVED` refreshed and re-approved 4 cards.

Passed:
- Discovery by card.
- Routing to Harness Specialists (`aurora-support`, `hr-assistant`) and to the A2A JSON-RPC
  Specialist `aurora-faq-a2a`.
- The container router (`deleg-e2e-router-sdk`).
- Per-Specialist memory actors (`<specialist>__a2a-demo`).
- REJECT hides a card at once; the router degrades honestly; re-APPROVE restores it.
- The hop limit refuses the third hop.
- `call_agent` refuses names that were not discovered.
- The execution role shows exactly `DelegationDiscover` / `DelegationInvokeRuntimes` /
  `DelegationInvokeHarnesses`.

Found and fixed during the run:
- A delegating turn takes 40–85 s, so the A2A demo route now streams SSE with heartbeats
  instead of hitting the 50 s sync deadline (commit 2c2fdac2).
- The backfill now re-submits PENDING_APPROVAL records and takes `--only-status`
  (commit ff0e6f9f).

Not verified live:
- The `live`-endpoint happy path (dev has no gated agent).
- The isolated-project boundary tags (Task 17 item 9).
- Budgets on the demo stream.

