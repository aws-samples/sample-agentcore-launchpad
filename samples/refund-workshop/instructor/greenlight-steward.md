# Greenlight steward (refund lab, part 3, option 2)

A system preset that runs AWS Greenlight for Agents for the learner inside Launchpad,
so the learner needs no coding assistant of their own. The learner stays the policy
owner: the model proposes, and Approve, Enforce and Switch to enforce run only when
the learner confirms each one in the console.

Code: `backend/app/greenlight_steward/`, preset `greenlight-steward` in
`backend/app/system_agents/presets.py`, tests `backend/tests/test_greenlight_steward.py`.

## What runs where, and as whom

| Part | Where | Identity |
|---|---|---|
| The model loop (GPT-6.2 Sol, `global.openai.gpt-6.2-sol`, Converse) | AgentCore Harness `greenlight-steward` | the preset's own execution role: model invoke, read of its versioned skill prefix, telemetry. No Greenlight, IAM, CloudWatch-dashboard or AgentCore-control permission. In the workshop it carries `launchpad-permissions-boundary` (the instance's `sitecustomize` guard adds it to every CreateRole) |
| Reading the plugin's `SKILL.md` and `references/*.md` | Launchpad backend (inline function `greenlight_read`) | none (local files) |
| Every Greenlight action (`sh scripts/run …`) | Launchpad backend, as a subprocess in the plugin folder (inline function `greenlight_run`) | the console's own identity: in the workshop the instance role `WSParticipantRole` (session name = instance id) — the same role the learner holds, through the profile `launchpad-greenlight` whose `credential_process` is `app.greenlight_steward.credentials` |
| Approve, Enforce, Switch to enforce, Rollback, Remove, Accept | Launchpad backend, only after `POST /api/greenlight-steward/changes/{id}/confirm` with the change's one-time code, by the conversation's owner | the same console identity; the ledger row `greenlight_changes` records who confirmed, when, the exact command and what it returned |
| Greenlight's simulation-result writes | Greenlight service, through FAS | the caller of `SimulatePolicies` (the console identity) |

The boundary is not widened. The Harness role needs nothing from it beyond model
invoke and telemetry; every Greenlight call is made by the console identity, whose
permissions the workshop's participant policy already scopes to the lab gateway,
policy engine and `PolicyBuilder-<gateway id>` dashboard (participant-policy-refund
`GreenlightService` / `GreenlightDashboard`, participant-policy-0 for CreatePolicy /
UpdatePolicy / DeletePolicy / UpdateGateway, `PassRefundServiceRoles`).

Launchpad adds its own scoping on top (`commands.py`): only `sh scripts/run` actions of
listed modules; the sample agent, Strands Box, access analysis, results-bucket create
and exports are refused; `--project-dir`, `--profile` and `--region` are fixed; every
ARN, Region, gateway, engine, runtime and bucket value on the command line or in the
stdin JSON must name the lab's own resources.

## Results bucket

The plugin needs a results bucket and the participant cannot create
`greenlight-results-<account>-<region>`. The steward fixes it to the console's
artifacts bucket (`launchpad-artifacts-<account>-<region>` on the shared console) with
the key prefix `greenlight/<lab prefix>/`, so results land under
`greenlight/<lab prefix>/simulations/*`. The participant policy's `LaunchpadBuckets`
statement already allows `s3:PutObject`, `GetObject`, `GetObjectVersion` and
`ListBucket` on `launchpad-*`, and the bucket is versioned, SSE-S3 and TLS-only. No
lifecycle rule expires these objects; the event's account is reclaimed afterwards.

## Enabling it

1. The refund lab binding (`LAUNCHPAD_REFUND_WORKSHOP`) is configured and serves.
2. Fetch the plugin at bootstrap or AMI build time, outside this repository, and
   verify its hash. Never commit it: its licence is `LicenseRef-AWS-Intellectual-Property`.
   Public source used so far: `https://downloads.aws.com/aws-greenlight/plugins/LTS/`
   (0.2.1). Whether a workshop may redistribute or pre-install it is an open question
   for the owner.
3. Build the dogwood CLI 1.1.0 (`cargo +1.97.1 install --locked --root
   ~/policy-builder-deps dogwood-cli@1.1.0`; about 135 s with 4 jobs). It has no
   prebuilt binary.
4. Set, for the backend process:

   ```
   LAUNCHPAD_GREENLIGHT_STEWARD='{"plugin_dir":"/opt/greenlight/skills/agent-policies","dogwood":"/home/ubuntu/policy-builder-deps/bin/dogwood"}'
   ```

   Optional keys: `uv` (full path; else `uv` on PATH) and `model_id` (else
   `global.openai.gpt-6.2-sol`).
5. An administrator installs the preset from System presets (it is listed only when
   steps 1-4 hold).

## Before an event

- The account must be subscribed to GPT-6.2 Sol (Marketplace product
  `prod-vznp63pbdpexe`). Neither `launchpad-permissions-boundary` nor the participant
  policy's `SubscribeLabModelsOnly` lists it, so a bounded role cannot subscribe on
  first use. Either the account is subscribed ahead of the event, or `model_id` points
  at a listed model (GPT-6.1 Sol, `prod-qco655ut2vn54`).
- The account needs Greenlight preview access (only allowlisted accounts may call it).

## Not verified without an event

- That `CreateHarness` accepts a preset with `allowedTools: []` and a skill bundle,
  and that the invoke-time inline functions are honoured on it.
- That GPT-6.2 Sol drives the plugin's multi-step protocol well enough.
- That Greenlight's FAS write into the artifacts bucket is accepted.
- `access-analyzer:CheckNoNewAccess` (the participant lacks it) and whether any step the
  steward runs needs it; `ManageAdminPolicy` if a policy is not gateway-scoped.
- That `UpdateGateway` (Switch to enforce) passes the gateway role with the
  participant's `PassRefundServiceRoles`.
- Long `agentcore.deploy apply` runs behind CloudFront: the confirm request returns at
  once and the change finishes on a background thread; the console reads it back with
  `GET /api/greenlight-steward/changes/{id}`.
