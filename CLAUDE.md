# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

AgentCore Launchpad is a sample asset (sample code, for non-production usage): one React console over one
FastAPI backend that wires the real Amazon Bedrock AgentCore services (Runtime,
Harness, Memory, Gateway, Identity, Registry, Policy/Cedar, Evaluation, Observability)
into a unified **create → deploy → invoke → observe** experience. Everything targets a
real AWS account, in whatever AgentCore region each workspace names (the
`default` workspace's comes from `config/launchpad.yaml`); there is no mock plane. Read
[docs/architecture.md](docs/architecture.md) first — it is the authoritative,
up-to-date map of how each console feature backs onto an AgentCore service and resource.

## Commands

All Python is managed by **uv** — run backend/infra commands from their own directory
with `uv run`, never bare `python`/`pip`.

**Before starting/stopping/updating the running stack**, read the agent runbooks:
[docs/agent-runbook-dev.md](docs/agent-runbook-dev.md) (local dev) /
[docs/agent-runbook-prod.md](docs/agent-runbook-prod.md) (prod, systemd) — they carry
the precondition probes and restart side-effect traps the table below does not.

| Task | Command |
|---|---|
| Full verify gate (**run before reporting done**) | `make verify` |
| Run local stack (backend :8000, frontend :5173) | `make dev` |
| Same stack in the background (PID-owned, logs under `.run/`) / stop it | `./start.py` (`--prod` = local prod preview) / `./stop.sh` |
| One-time infra + AgentCore bootstrap (idempotent) | `make bootstrap` |
| Backend only / frontend only | `make backend` / `make frontend` |
| Backend lint + tests (parallel, as the gate runs them) | `cd backend && uv run ruff check . && uv run pytest -q -n auto` |
| Single backend test (serial — omit `-n`) | `cd backend && uv run pytest tests/test_agents_api.py::test_name -q` |
| Frontend lint / typecheck / unit tests / build | `cd frontend && npm run lint && npx tsc --noEmit && npm test && npm run build` |
| Coding runtime server tests (Node, fake app-server, no AWS) | `cd backend/app/coding/image && node --test 'test/*.test.mjs'` |
| i18n key parity (en ↔ zh-CN) | `python3 scripts/i18n_check.py` |
| zh-CN full-width punctuation (`--fix` to convert) | `python3 scripts/i18n_zh_punct.py --check` |

`scripts/verify.sh` (= `make verify`) is the canonical gate: backend ruff+pytest, the
coding runtime's `node --test` suite, infra ruff+pytest, a `start.py`/`stop.sh` lint +
syntax check, frontend eslint+tsc+vitest+vite-build, i18n parity, and zh-CN full-width
punctuation. It must pass before any change is considered complete. The gate runs the
backend suite in parallel via `pytest-xdist` (`-n auto`, ~1 min on 8 cores instead of
~6.4 min); `-n` is deliberately **not** in `addopts`, so one named test stays serial.

**`backend/tests/` vs `backend/scripts/e2e_*.py`:** `tests/` are hermetic unit tests
(SQLite is redirected to a temp DB in `conftest.py`; AWS is stubbed) and run in
`make verify`. The `e2e_*.py` scripts hit **real AWS** and require `make bootstrap` +
credentials — they are not part of the verify gate.

## Repo layout

`backend/` FastAPI control plane · `frontend/` React (Vite) console · `infra/` CDK app
(`launchpad-base` stack) · `scripts/` bootstrap/teardown/dev/verify · `config/`
generated `launchpad.yaml` · `docs/` architecture/api/setup/troubleshooting (all
bilingual) · `vendor/skillopt/` vendored Skill Lab engine · `samples/` demo assets
(BYOC, datasets, policies, per-demo seed/presenter scripts). See the table in
[README.md](README.md#repo-layout).

## Architecture — the load-bearing patterns

These are the abstractions that span many files; understanding them is what makes you
productive here. The per-feature detail lives in `docs/architecture.md` (and, in a
checkout that has them, the local-only Trellis specs under `.trellis/spec/launchpad/`).

- **Four creation methods, one pipeline.** 方式A (Claude Agent SDK → ARM64 container),
  方式B (managed Harness, no build), 方式C (`zip_runtime`: a generated Strands agent),
  and `byoc` (member-uploaded code zip / Dockerfile context / existing ECR image)
  all converge into the ordered stages `generate → package → provision → deploy →
  register` in `backend/app/deployer/pipeline.py`. Each method registers one callable
  per stage (or omits it) via `register_method()`; the method modules
  (`deployer/harness.py`, `zip_runtime.py`, `container.py`, `byoc.py`) are imported
  **for their side effects** in `app/main.py`, so a new method must be imported there
  to exist. Method `studio` (the retired Strands Studio canvas) stays registered for the
  agents that exist; `POST /api/agents` refuses it (docs/studio-integration.md).

- **Deploy is an async, resumable job.** `POST /api/agents` returns `202` with a
  `job_id`; the job runs on a background thread, persisting per-stage status onto the
  `Deployment` row and JSONL events onto `Job.log`. `resume_pending_jobs()` runs on
  startup and re-runs interrupted jobs from the first non-succeeded stage — so stages
  should be idempotent.

- **One invoke chain for both entrances.** The Chat console (`/api/chat/{id}`) and the
  public `/v1` API share the single entry point `app.services.invoke.invoke_agent_text`
  (+ `app.services.chat.chat_stream` for SSE). `/v1` only adds `X-Api-Key` auth
  (sha256-hashed); everything downstream of method dispatch is identical. Change invoke
  behavior in one place, not per-router.

- **AWS is the source of truth; the SQLite ledger holds only identifiers + derived
  progress.** The ledger (`data/launchpad.db`, models in `app/models/ledger.py` plus the
  evaluation/optimization models) stores agents, deployments, jobs, chat sessions, api
  keys, policy decisions, eval datasets/runs, and experiments. Authoritative resource
  state (runtime status, registry record status, traces, eval results) is always read
  back from AWS.

- **All boto3 clients are built in exactly one place.** `app/services/aws_clients.py`
  constructs every AWS client/session, keyed by a `WorkspaceContext` (account, region,
  future assume-role) from `app/services/workspace.py`; a hermetic guard test
  (`tests/test_client_funnel.py`) fails on construction anywhere else. AgentCore client
  *names* stay in `app/services/agentcore/client.py`, and preview-API drift is contained
  there and in the sibling wrapper modules (`runtime.py`, `harness.py`, `registry.py`,
  `codebuild.py`). Everything else receives clients explicitly so tests can inject stubs
  — follow this; do not call `boto3.client(...)` elsewhere.

- **Config precedence:** defaults < `config/launchpad.yaml` < `LAUNCHPAD_`-prefixed env
  < init kwargs (`app/core/config.py`). `launchpad.yaml` is written by `make bootstrap`
  and is gitignored; before bootstrap the defaults keep the app importable/testable, but
  real AWS calls will fail.

- **Per-agent memory scoping.** One shared `launchpad_memory` singleton; the AgentCore
  namespace is keyed only on `{actorId}`, so the platform folds the agent id into the
  actor (`scoped_actor(agent_id, human)` → `<agent>__<human>`) to partition both
  short-term events and long-term facts per agent. The ledger still stores the bare
  human actor for display. A spec may pin its own `memory.memory_id` only if the
  workspace *manages* it (bootstrap memory or a `managed_memories` row —
  `services/memory_ownership.py`): the AWS account is not the workspace boundary.

- **A gated agent serves production through a named `live` endpoint.** `UpdateAgentRuntime`
  / `UpdateHarness` auto-roll DEFAULT, so an agent with `endpoint_mode="live"` is invoked
  with `qualifier="live"` on every path (`services/invoke.production_endpoint`) and a
  deploy lands on `candidate` until the Agent-DLC gate is signed (`app/dlc/releases.py`).
  A new invoke path must go through `production_endpoint`, or it bypasses the gate. The
  criteria / golden-set / calibration / gate model is mapped in `docs/architecture.md`.
- **Outside callers do not reach an agent that can run commands** until an administrator
  allows it: share links, IM channels and `/v1` all ask `services/external_entry.py`, per
  turn and about the version that is served. A new entrance without a console session asks
  it too; a new way for an agent to run code is named in `services/command_access.py`.
- **Console authorization is one default-deny table.** Every `/api` route must be
  classified (`ADMIN` / `MEMBER` / `PUBLIC` / `perm:<key>`) in
  `app/core/route_policy.py`; an unclassified route raises, and
  `tests/test_route_policy.py` fails on drift in both directions — so a new endpoint
  needs a row there in the same change.

- **A spec and a failed deploy are shown through one reader.** The values set in a spec and the
  whole text of an error are for who may deploy the agent. Anything that answers with
  `Agent.spec`, a copy of it, or a deploy's error, stage detail or log goes through
  `services/spec_view` (`reader: Reader = Depends(require_reader)`); the default reader shows
  less. A new `AgentSpec` field is hidden until it is listed in `core/spec_values.SPEC_FIELDS`, and
  a test fails until it is.
  An error that is stored or sent shorter goes through `core/failure_reason.kept_reason`, which
  masks and then cuts; `tests/test_reason_cut_guard.py` fails on any other cut.

- **The files of a Skill are changed through one check.** `skills/<name>/` is read by every deploy and by
  a Harness at session start, so writing there goes inside `services/skill_edits.editing`: it takes the
  permission to redeploy every agent that uses the Skill, and keeps an agent from being saved with it
  meanwhile. A writer that names no `editor` changes only Skills no agent uses.

- **System-managed presets are server-owned.** `Agent.system_key` (never settable via
  `AgentSpec`) marks a platform preset (`backend/app/system_agents/`); the ordinary
  redeploy/delete/convert routes refuse such rows before any AWS call, and admins
  install/repair/uninstall only through `/api/system-agents`. Nothing installs on
  startup or on a read. Preset skills upload to the versioned
  `system-skills/<name>/<version>/` S3 prefix, disjoint from member-writable prefixes.

- **Agents calling agents share one call core.** Agent tools and Delegation
  (`discover_agents` / `call_agent`) both run `templates/agent_call_support.py.tmpl`: it
  probes the `live` endpoint before DEFAULT and scopes the Specialist's memory actor as
  `<specialist>__<human>` (ADR-0001/0002). A new agent-to-agent call path must reuse it.

## Frontend conventions

React + Vite + `react-router-dom`, TypeScript strict. There are **two consoles** over
the same backend, both routed in `src/App.tsx`:

- **V2 (the default)** — `/v2/*` under `src/v2/` (`V2Shell.tsx`, its own component kit
  in `v2/ui.tsx`, styles scoped under `.v2` / `body.v2-body` in `v2/v2.css`): Home,
  Agents, Eval (data / tasks / insights / evaluators / experiments; tasks has one-off and
  continuous tabs, the latter being online evaluation), Assistant (the architect),
  Registry, Knowledge Bases, AWS Context (Agent Contexts), COA Context (Legacy), Skill
  Lab, Chat, Observability, Memory, Governance, Users, Workspaces, Connections,
  Announcements, Videos. New UI work lands here.
- **Classic** — the original routes (`/agents`, `/registry`, `/chat`,
  `/evaluation`, …). Once V2 is chosen (`lib/ui-version.ts` / `useUiVersion()`), they
  render inside `<V2Shell classic />`, and classic URLs that have a native V2 page
  redirect to it, so cross-module links work in both consoles.

The "Console V2" section of `docs/architecture.md` covers the switch and which flows
are still classic. Complex pages expose **sub-pages via a `?view=` query param** (e.g.
`/v2/agents?view=detail&id=`, Evaluation's `?view=experiment|evaluators|datasets`)
rather than nested routes — follow that pattern for new sub-surfaces. `src/lib/api.ts`
is the single typed client for the backend; keep its interfaces in sync with the FastAPI
schemas. All user-facing strings are i18n keys with **en + zh-CN parity enforced** by
`scripts/i18n_check.py`. Chinese copy uses **full-width punctuation** (`，：；？！（）`)
wherever a mark touches CJK text; `scripts/i18n_zh_punct.py --check` gates it and `--fix`
converts mechanically (placeholders, backticks, URLs, ARNs and Latin-only fragments are
never touched).

## Demo video production

Before recording, editing, generating narration for, or publishing demo videos, read
[Demo video production](docs/demo-video-production.md) for the requirements and
lessons learned. Load this guide only when working on videos.

## Conventions & gotchas

- **All documentation is written in English** (per the launchpad spec index), even
  though the product UI and top-level docs are bilingual.
- **`AGENTS.md` mirrors this file's body** (everything below the title, above its Trellis
  block) for non-Claude agents — update both in the same commit;
  `backend/tests/test_agents_md_mirror.py` fails on drift.
- Python: ruff (line length 100, target py312, rules `E,F,I,W,UP,B`); FastAPI routers
  live in `app/routers/` (console `/api`) and `app/routers/public_api.py` (public `/v1`);
  errors go through `app/core/errors.register_error_handlers`.
- `bedrock-agentcore` is a **preview SDK pinned to `1.30.*`** — treat API shapes as
  volatile and keep the volatility inside the `agentcore/` wrappers.
- `vendor/skillopt/` is a trimmed, vendored SkillOpt subset that the platform runs
  **only as a subprocess**. Its pin and patches are recorded in
  `vendor/skillopt/LAUNCHPAD_DEVIATIONS.md`; add any new patch there, and prefer editing
  the platform-side integration over the vendored code. `vendor-src/*` holds
  gitignored upstream clones (each with its own `CLAUDE.md`) kept for reference only.
  `backend/scripts/deploy_frontdesk_agent.py` deploys the A2A demo's front-desk Routing
  agent from the `routing-agent` template. Don't apply this file's rules to the vendored
  code or the upstream clones blindly.

## Agent skills

### Issue tracker

Issues live in GitHub Issues for aws-samples/sample-agentcore-launchpad (via `gh`). See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
