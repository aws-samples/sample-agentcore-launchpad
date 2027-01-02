# Launchpad deviations from upstream SkillOpt

Vendored subset of https://github.com/xiehust/SkillEvalOpt_Studio
(a fork of microsoft/SkillOpt, MIT — see `LICENSE`).

- **Upstream pin:** commit `ae82de4df9176d7eef726a8a9e1991520bcc7ba3` (2026-08-18).
- **Consumed by:** `backend/app/skill_lab/` — always as a *subprocess* running in the
  dedicated venv below `data/skill-lab-venvs/` (`backend/app/skill_lab/venv.py`).
  Launchpad backend code must never import modules from this tree in-process
  (`backend/app/` import rule; the boto3 funnel guard does not scan this tree).
- Re-vendoring: re-copy the subset from a newer upstream commit, re-apply the
  patches below, update the pin.

## Subset (what was copied)

`scripts/{evaluate_skill,train,generate_tasks}.py`, `configs/{_base_,skilleval}/`,
`deploy/agentcore/{Dockerfile,codex-config.toml}`, and the `skillopt/` package minus: all benchmark
envs (`envs/*` except `base.py`, `__init__.py`, `skilleval/`), `scheduler/`
(unused placeholder), `engine/plugin_trainer.py`, `evaluation/plugin_gate.py`,
`model/{codex_backend,router}.py` (unreferenced by the vendored entry points).
Also copied (2026-08-18): `data/skilleval_demo/` — the self-authored demo
skills (`logtriage_skill`, `logtriage_skill_v2`, `report_skill/initial.md`) and
demo task sets (`logtriage_tasks/`, `report_tasks/`, `xlsx_tasks.json`), seeded
by `backend/app/skill_lab/samples.py` as registry records + read-only sample
task sets. Deliberately NOT copied from upstream's sample surface: `ckpt/`
paper-checkpoint skills (research payloads stay out of this public repo) and
the benchmark subsets (searchqa/livemath/officeqa — external dataset content;
upstream itself only commits ID-only manifests for licensing reasons).

Not copied: `skillopt_studio/`, `skillopt_webui/`, `skillopt_sleep*/`, `plugins/`,
`tests/`, `ckpt/`, `data/` (except `data/skilleval_demo/` above), docs,
`scripts/agentcore/` (replaced by Launchpad bootstrap).

## Patches

### 1. `skillopt/model/bedrock_chat.py` (new) + dispatch wiring

Bedrock-native chat backend on boto3 `bedrock-runtime` Converse for the
optimizer role (reflection/patch generation and the skilleval chat judge) —
zero-key: default credential chain (instance role), no endpoint/bearer/CLI.
Wired in `model/__init__.py` (imports, four chat dispatch branches, token-summary
merge, reset/effort/deployment fan-outs), `model/backend_config.py` (optimizer +
target allow-lists), `model/common.py` (aliases `bedrock`/`bedrock_chat`, default
model `global.anthropic.claude-opus-5-5`). All edits carry a `# LAUNCHPAD PATCH`
marker. `tools`/`tool_choice`/`return_message` raise `NotImplementedError`
(no optimizer-role caller in this subset passes them).

### 2. `deploy/agentcore/Dockerfile` rework

Upstream copied host `claude`/`codex` binaries into the image. This variant
installs pinned CLIs inside the image (reproducible, host-independent): claude
via the official installer (`ARG CLAUDE_CLI_VERSION=2.1.294`, a ceiling: 2.1.295+ with an empty HOME makes Opus 5.5 flag rollouts as `[cyber]`) and codex via the
official standalone GitHub release binary (`ARG CODEX_CLI_VERSION=0.166.0`,
asset `codex-aarch64-unknown-linux-musl.tar.gz`). The image is built by
Launchpad's CodeBuild ARM64 pipeline from a context assembled in
`backend/app/skill_lab/worker_build.py` (upstream's `build_and_push.sh` and
`scripts/agentcore/setup_infra.py` are not vendored).

`codex-home/` is staged by the assembler, not committed wholesale:
`deploy/agentcore/codex-config.toml` (this tree, Launchpad variant — same
`amazon-bedrock-runtime` provider with a `global.openai.gpt-6.1-sol` default — upstream uses the Mantle `amazon-bedrock` provider with `openai.gpt-5.6-sol`; the runtime provider needs codex >= 0.155) plus
`model-catalogs/bedrock-models.json` read from the backend host's
`~/.codex/model-catalogs/` at context-assembly time, with upstream's `{}`
fallback when absent. The catalog is deliberately never committed: it embeds
OpenAI-proprietary `base_instructions` prompt text, which must not enter this
public repository. Both blobs are part of the content-addressed image tag, so a
host catalog change rolls the worker.

### 3. `requirements-launchpad.txt` (authored, replaces upstream `requirements.txt`)

The import closure of *this subset* only, so the venv stays small: upstream's
`numpy`/`httpx` are dropped (nothing in the vendored tree imports either — they
serve the excluded benchmark envs), and `json_repair` is promoted from an
upstream extra to a hard dependency, because its absence makes
`skillopt.utils.json_utils` silently drop a malformed judge/analyst edit and the
malformed-JSON case is exactly the non-OpenAI backend this integration uses.
Floors otherwise match upstream's, except `Pillow>=13.0` (upstream: `>=10.0`), raised for
security fixes. What is installed is `backend/app/skill_lab/requirements-lock.txt`, which is
made from this file and has a hash for every package. After a change here, make it again with
the command at its top; the next update or bootstrap then installs a new environment.

### 4. `scripts/validate_tasks.py` (new, launchpad addition)

Thin CLI over `skillopt.envs.skilleval.dataloader.load_tasks` so the Launchpad
backend's task-set validation is by construction identical to what
`evaluate_skill.py` / `train.py` accept. JSON-on-stdout protocol; exit 0 when
the validator ran (failures are data). The only third-party import the loader's
chain reaches is `openai` (via `skillopt.model.azure_openai`), which the script
replaces with a placeholder when absent — `load_tasks` never calls a model, so
verdicts are identical either way (checked against the real venv interpreter).
That is what lets hermetic backend tests run this validator with a bare
interpreter instead of requiring the provisioned venv.

### 5. `skillopt/model/codex_harness.py` — judge CODEX_HOME seeding

`_run_codex_judge_cli` runs codex with an isolated, initially-empty
`CODEX_HOME` — fail-closed against user config/rules/session leakage, but it
also pins the judge client to codex's default `openai` provider (needs
`OPENAI_API_KEY`). The patch copies top-level files from the directory named
by `SKILLOPT_JUDGE_CODEX_HOME` (when set) into the fresh home before launch,
so a Bedrock-only deployment can seed `config.toml` (amazon-bedrock-runtime provider,
us-east-1, web_search disabled, multi_agent_v2 off) plus the model catalog.
Isolation is otherwise unchanged; the env var unset = upstream behavior. The
seed is materialized per job submit by the launchpad runner
(`ensure_judge_codex_home`), never committed (the catalog embeds proprietary
model instructions).

Second part of the same patch: the judge's Artifact MCP server is registered
with `default_tools_approval_mode="approve"`. codex >= 0.147 gates MCP tool
calls behind an approval prompt unless the tool is annotated read-only, and
the judge's `approval_policy="never"` cancels every prompt — verdicts then
report "Artifact MCP inventory 调用被取消" with zero evidence (live-reproduced
2026-08-19). "approve" is codex's pre-approved mode; the server is required,
networkless and bwrap-sandboxed, so the prompt protects nothing here.

### 6. `skillopt/envs/skilleval/evaluator.py` — text-judge output evidence

Both chat-judge entry points include modified seeded files when the rollout
manifest identifies them as outputs. Previously, a task that rewrote a supplied
report lost that report's body because every input path was excluded. Unchanged
inputs remain excluded. Text evidence permits 16,000 characters per file and
64,000 total (still at most eight files), with explicit truncation markers.
This lets ordinary reports include their findings and next actions beyond the
old 2,000-character preview. Scoring instructions and verdict parsing are unchanged.
Markdown task outputs should use chat/auto judging; the binary artifact inspector
does not support reading Markdown bodies.

### 7. `skillopt/model/agentcore_runner.py` — files under the session id, live sessions

`run_remote_exec` makes the session id before the S3 prefix and names the prefix after it
(`<prefix>/<session id>/` instead of `<prefix>/<job id>/`), because the worker role is
granted that prefix only (`docs/adr/0006-…`). Upstream computes both ids and the four keys
inside this one function, so the launcher `vendored_cli.py` cannot change it from outside.
The worker is unchanged: it takes the prefix from the request. Second, with
`SKILLOPT_AGENTCORE_LIVE_SESSIONS_DIR` set, the function keeps an empty file per session it
has not stopped, so that the backend can stop the sessions of a process it killed; unset =
upstream behavior. When re-vendoring, re-apply both `# LAUNCHPAD PATCH` hunks;
`backend/tests/test_skill_lab_isolation.py` fails without them. Upstream could take both
as they are.

## Known v1 limitations (deliberate)

- ~~Chat judge only~~ (lifted 2026-08-18): the host provisions `bwrap` and the
  runner passes the judge quartet, so `auto`/`agentic` judge modes work — see
  the launchpad spec (skill-lab-foundation §13). Binary-artifact tasks still
  fail closed when the host lacks the sandbox launcher, upstream's documented
  behavior. The inspector deps (mcp/openpyxl/Pillow/python-docx/
  python-pptx) ARE installed in the venv — `evaluate_skill.py` imports them at
  module load regardless of judge mode.
- Single-account credentials: the exec runner uses the process's default AWS
  credential chain; no assume-role support (`SKILLOPT_AGENTCORE_ROLE_ARN` patch
  reserved as a follow-up).
- Worker image has no ECR scan gate (unlike the agent-container deploy path):
  it is platform-owned bootstrap infrastructure, and a base-image CVE finding
  would otherwise block `make bootstrap`. Revisit if the posture changes.
- Runtime env deliberately omits upstream's `ANTHROPIC_SMALL_FAST_MODEL` pin:
  the claude CLI version is pinned in the image, so its default small-fast
  model is stable, and the live smoke passes without the extra pin.

## Binary task assets

Launchpad task files may use stable binary descriptors in `files` alongside legacy inline
strings. `load_tasks(..., assets_dir=...)` verifies each content-addressed blob and records
private `_asset_files` copy pairs; split serialization removes private fields and reload
reconstructs them. `evaluate_skill.py` and `validate_tasks.py` accept `--assets-dir`, the
training adapter accepts `assets_dir`, and rollout copies each blob to its declared relative
path before Runtime transport. The worker image pins openpyxl 3.1.5, Pillow 13.0.0, and pypdf
7.2.0 so supported XLSX/image/PDF inputs can be inspected in the microVM.

## Taskgen input attachments

`generate_tasks.py` gained `--attachments <manifest.json>` + `--attachment-assets <dir>`
(the manifest names documents; the directory holds their bytes keyed by sha256, both inside
the platform's immutable job snapshot). The manifest is decoded strictly before any model
call — JSON shape, non-empty array, name safety, case-insensitive duplicate names,
digest shape, size shape, byte presence and byte size are all checked — then each
document is copied to `data/<name>` in the generation work dir, which is the only channel
to a worker: `agentcore_runner.run_remote_exec` explicitly refuses `images`/`data_dirs`
because they reference host paths outside `work_dir`.

The prompt gains an "Attached documents" section stating that the same relative path is
what the evaluated agent will see, so a question the model writes ("open `data/rows.csv`")
stays true after import. Task items may carry `attachments: [<name>, …]`; the agent names
documents and never handles digests, because only the platform can mint a verified
descriptor. `validate_generated_tasks` rejects a declaration that is not an array, names a
document that was not attached, differs from the attached name in case, repeats a name, or
re-inlines an attached path through `files` — all as feedback for the existing one-retry
loop rather than a hard failure on the first attempt. `_bounded_task_summary` echoes
declared names so expansion context shows which documents existing tasks already use.

Upstream has no equivalent: it handles binary evaluation through separate envs with their
own `data_root` (`spreadsheetbench`, `officeqa`, `docvqa`) rather than through the skilleval
task schema, so there is nothing to converge with here.

## Replaced at start, not patched

The backend starts the vendored scripts through `backend/app/skill_lab/vendored_cli.py`,
which replaces these functions as their modules are imported. Nothing in this tree changes
for it, and the worker, which does not use the launcher, runs the vendored versions.

| Module | Function | Why |
|---|---|---|
| `skillopt/model/agentcore_runner.py` | `_make_clients`, `_fetch_json`, `_extract_tar_over_work_dir`, `run_remote_exec` | Sandbox output: plain files only, limits on size and number, on disk instead of in memory, free disk space, and the reply is kept when the output is refused |
| `skillopt/model/codex_harness.py` | `_persist_artifacts` | Appends a transcript instead of reading and writing all of them again |
| `skillopt/envs/skilleval/agentic_judge.py` | `run_deterministic_checks`, `_judge_with_snapshot`, `_build_sandbox_argv`, `_write_verdict_json`, `_persist_worker_trace` | Checks that open a task's files run in the judge's sandbox instead of this process; the sandbox is started with an empty environment; links in its directory are not followed |
| `skillopt/envs/skilleval/rollout.py` | `_rollout_one` | Puts the reply and usage of a refused task on its row |
| `skillopt/envs/skilleval/dataloader.py` | `_validate_id`, `_load_json_or_jsonl` | Task ids; size of a generated task file |

Re-vendoring: a function that was renamed or moved stops the script at import. For one whose
arguments or meaning changed, run `backend/tests/test_skill_lab_sandbox_output.py`, which
runs the real evaluation, training and task generation scripts through the launcher, and
`backend/tests/test_skill_lab_judge_sandbox.py` with `SKILL_LAB_TEST_PYTHON` set and `bwrap`
installed.
