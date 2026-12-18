# AWS Greenlight for Agents in Launchpad (operator guide)

Launchpad can run AWS Greenlight for Agents for any AgentCore Gateway it manages: a
user describes a rule in plain language, the `greenlight-steward` preset turns it into
Cedar policies with Greenlight (Analyze, Simulate, Verify), and the user approves,
enforces and switches the gateway's engine to enforce. The model only proposes. Every
Approve, Enforce, Switch to enforce, Rollback, Remove and Accept runs only when the user
confirms it in the console with a one-time code that the model never sees.

It is **off by default** and stays off until an operator installs the plugin and names
it in the settings. Nothing in this repository contains the plugin or the dogwood CLI.

The refund workshop uses the same feature with its own scope; its instructor page is
[`samples/refund-workshop/instructor/greenlight-steward.md`](../samples/refund-workshop/instructor/greenlight-steward.md).

## How it works

| Part | Where | Identity |
|---|---|---|
| The model loop (`greenlight-steward`, default `global.openai.gpt-6.1-sol`, no shell, no file tools, no memory) | AgentCore Harness | the preset's own execution role: model invoke, read of its versioned skill prefix, telemetry. No Greenlight, IAM, dashboard or AgentCore-control permission |
| Reading the plugin's `SKILL.md` and `references/*.md` | Launchpad backend (inline function `greenlight_read`) | none (local files) |
| Every Greenlight action (`sh scripts/run …`) | Launchpad backend, as a subprocess in the plugin folder (inline function `greenlight_run`) | the console's identity for the conversation's workspace: the hub's own credentials, or the spoke role it assumes for a cross-account workspace. The plugin signs with the private profile `launchpad-greenlight`, whose `credential_process` is `app.greenlight_steward.credentials` |
| Approve, Enforce, Switch to enforce, Rollback, Remove, Accept | Launchpad backend, only after `POST /api/greenlight-steward/changes/{id}/confirm` with the change's code, by the conversation's owner | the same console identity; the `greenlight_changes` ledger row records who confirmed, when, the exact command and what it returned |
| Greenlight's simulation-result writes | the Greenlight service, through FAS | the caller of `SimulatePolicies` (the console identity) |

CloudTrail shows the console identity. Who confirmed each change is in the Launchpad
ledger.

### Scope

A conversation acts on exactly one scope, re-read before every turn and every
confirmation:

- **A managed gateway** (opened from **Gateway governance** → the gateway → **Greenlight**):
  an MCP Gateway in the workspace's account and Region that carries Launchpad's Manage
  tags and has a policy engine attached. The scope is that gateway and its sub-resources,
  that engine and its policies, the Lambda functions its targets invoke, its execution
  role (passed by Switch to enforce), the `PolicyBuilder-<gateway id>` dashboard and the
  results location. If the gateway's engine changes, the conversation is refused, and
  you open a new one.
- **The refund lab** (in the lab project): the workshop's gateway and engine, plus the
  lab's own `rw90-…` roles, functions, buckets, runtime, knowledge base and AWS Context
  reads.

Every ARN, Region, gateway, engine, runtime, function and bucket the model writes, on the
command line or in the stdin JSON, must belong to the active scope. `--project-dir`,
`--profile` and `--region` are fixed by Launchpad. Only `sh scripts/run` actions of the
listed modules run. The sample agent, Strands Box, access analysis (it creates Network
Access Analyzer resources), creating a results bucket, exports and `scripts/tool` (the
bare AWS CLI and dogwood) are refused (`app/greenlight_steward/commands.py`).

## Enabling it

1. **Fetch the plugin yourself.** Its licence (`LicenseRef-AWS-Intellectual-Property`)
   forbids redistribution, so Launchpad cannot ship it. Download a release from the AWS
   Greenlight distribution (`https://downloads.aws.com/aws-greenlight/plugins/LTS/` at
   the time of writing), verify its checksum, and extract it outside this repository,
   for example to `/opt/greenlight/greenlight-for-agents/<version>/`. The backend needs
   its `skills/agent-policies` folder (`SKILL.md`, `references/`, `scripts/run`,
   `scripts/pyproject.toml`, `scripts/uv.lock`). Make it readable by the backend's
   service user; it can be read-only, because the plugin writes nothing there.
2. **Build the dogwood CLI** 1.1.x: `cargo +1.97.1 install --locked --root <root>
   dogwood-cli@1.1.0`. It has no prebuilt binary.
3. **uv** must be on the backend's PATH (or name it in `uv`), with a Python 3.11+ it can
   find. Optionally prewarm the plugin's locked dependencies as the service user:
   `cd <plugin>/skills/agent-policies && sh scripts/run project.config show --project-dir "$(mktemp -d)"`
   (no AWS call).
4. **Settings** (env `LAUNCHPAD_GREENLIGHT_STEWARD`, JSON, or `greenlight_steward:` in
   `config/launchpad.yaml`):

   | Key | Meaning |
   |---|---|
   | `plugin_dir` (required) | absolute path of the `skills/agent-policies` folder |
   | `dogwood` | full path of the dogwood CLI (else the plugin looks in `~/policy-builder-deps/bin`, `~/.local/bin`, PATH) |
   | `uv` | full path of uv (else PATH) |
   | `model_id` | the preset's model (default `global.openai.gpt-6.1-sol`) |
   | `results_bucket`, `results_prefix` | the results location (below) |
   | `regions` | the Regions the preview may be used in (default `["us-east-1"]`) |
   | `accounts` | optional: the accounts known to be on the preview allowlist |

   Example:

   ```
   LAUNCHPAD_GREENLIGHT_STEWARD='{"plugin_dir":"/opt/greenlight/greenlight-for-agents/0.2.1/skills/agent-policies","dogwood":"/opt/policy-builder-deps/bin/dogwood"}'
   ```

5. **Model access.** The preset's execution role has no `aws-marketplace` permission, so
   it cannot complete the account's Marketplace subscription to its model on first use.
   Subscribe the account first, for example with one `aws bedrock-runtime converse` call
   to the model as an identity that may subscribe; until then every turn fails with
   "not authorized to perform the required AWS Marketplace actions".
6. Restart the backend. An administrator installs **AWS Greenlight steward** from System
   presets. It is listed only once step 4 holds.

Do not give the plugin AWS credentials, profiles or `AWS_*` variables. The backend
writes its own private AWS config per scope under `data/greenlight-steward/` (`0700` /
`0600`).

## Preview limits

AWS Greenlight for Agents is a preview: it answers only in its preview Regions and only
for allowlisted accounts. Launchpad says so **before** a call fails:

- **Region**: no AWS call. The workspace's Region must be in `regions` (default
  `us-east-1`; plugin 0.2.1 itself knows more launch Regions, so widen the list only
  where the service actually answers for you).
- **Account**: there is no API that tells whether an account is allowlisted. If you know,
  list the allowlisted accounts in `accounts`, and any other account is refused up front.
  Otherwise the first Greenlight call from the account decides it: a refusal is
  remembered for the account and Region in that backend process, and every later
  request says so.
- `GET /api/greenlight-steward` reports `preview: {region, regions, region_supported,
  account, account_allowlisted, access, usable}`. Opening a conversation, and every turn,
  is refused with `409 greenlight_steward.preview_unavailable` while `usable` is false.
  The page shows the reason and disables the composer.

## IAM

The console identity (not the agent's role) makes every Greenlight-related call. It
needs, for the chosen scope:

| Purpose | Actions | Resource |
|---|---|---|
| Greenlight service | `greenlight:AnalyzePolicies`, `greenlight:CheckAction`, `greenlight:SimulatePolicies` | `*` (no resource type in the Service Authorization Reference) |
| Dashboard | `cloudwatch:PutDashboard`, `cloudwatch:GetDashboard`, `cloudwatch:DeleteDashboards` | `arn:aws:cloudwatch::<account>:dashboard/PolicyBuilder-*` |
| Policies on the engine | `bedrock-agentcore:CreatePolicy`, `UpdatePolicy`, `DeletePolicy`, `GetPolicy`, `ListPolicies` | the engine and `policy-engine/<id>/policy/*` |
| Gateway | `bedrock-agentcore:GetGateway`, `UpdateGateway`, `InvokeGateway`, `ManageResourceScopedPolicy`, `ListGatewayTargets`, `GetGatewayTarget` | the gateway |
| Switch to enforce | `iam:PassRole` on the gateway's execution role, with `iam:PassedToService = bedrock-agentcore.amazonaws.com` | the gateway role |
| Results | `s3:PutObject`, `s3:GetObject`, `s3:GetObjectVersion` on `<bucket>/<prefix>simulations/*`, `s3:ListBucket` on the bucket | the results location |
| Onboarding reads | `logs:DescribeDeliveries`, `logs:DescribeDeliverySources`, `logs:GetDeliveryDestination`, `logs:FilterLogEvents` on the gateway's log group, `iam:GetRole` / `GetRolePolicy` / `ListRolePolicies` / `ListAttachedRolePolicies` on the gateway role | as listed |

`ManageAdminPolicy` is needed only for a policy that is not scoped to the gateway, which
Launchpad's checks do not produce. `access-analyzer:CheckNoNewAccess` belongs to access
analysis, which Launchpad refuses.

- **Cross-account workspaces**: the spoke template
  (`infra/spoke/launchpad-workspace-role.yaml`) has an opt-in parameter
  `EnableGreenlight` (default `"false"`). `"true"` attaches the managed policy
  `<RoleName>-greenlight` with the Greenlight, dashboard and log-delivery rows above.
  The role already holds `bedrock-agentcore:*`, `iam:PassRole` on `launchpad-*` roles to
  `bedrock-agentcore` and S3 on `launchpad-*` buckets. A gateway role or a results bucket
  outside those names needs a grant of your own. The receive-only prod template does not
  carry the parameter. Adding the parameter raised the templates'
  `launchpad:template-version` to 7, so a hub on this build shows existing spokes as
  `outdated` until each spoke stack is updated (`aws cloudformation deploy …
  --parameter-overrides EnableGreenlight=true` to turn Greenlight on at the same time;
  see [cross-account-workspaces.md](cross-account-workspaces.md)).
- **The hub's own account** runs on the credentials you start the backend with. Grant
  the rows above to that identity yourself.
- **The workshop** keeps its participant policy as it is (it already has these rows,
  scoped to the lab).

## Results location

Greenlight writes simulation results to `<bucket>/<prefix>simulations/*` through FAS, as
the caller. Launchpad fixes the location; the model cannot change it, and the plugin's
**Create a bucket for AWS Greenlight** is refused. The default is the workspace's
artifacts bucket under `greenlight/<scope>/`, where `<scope>` is the gateway id (or the
refund lab prefix). Set `results_bucket` and/or `results_prefix` (a `{scope}` placeholder
is replaced) to use another location. Launchpad adds no lifecycle rule; add one for
`<prefix>simulations/` if the bucket keeps objects. A bucket policy that allows only some
source IPs or VPC endpoints refuses the FAS write.

## Who may do what

| Route | Permission |
|---|---|
| status, gateway scope, conversations, turns, read a change, reject | `perm:project.use` |
| confirm a change | `infra`, like Gateway governance's own policy writes: `project.write` while the workspace holds one project, an administrator once it holds several |

Conversations and changes belong to the member who opened them. A change runs once,
within 30 minutes, for its owner, with its code. A newer request supersedes an open one.

## What has been checked in an AWS account

In one account, in us-east-1, with a same-account workspace:

- `CreateHarness` accepts the preset with `allowedTools: []`, and the inline functions
  sent at invoke time are honoured.
- GPT-6.1 Sol drives the plugin from onboarding to Switch to enforce (and Remove), with
  every change confirmed in the console.
- The FAS write into the results location is accepted.
- `UpdateGateway` passes the gateway role (`iam:PassRole`).
- Analyze and Simulate on a shared managed gateway leave its policies and engine mode
  untouched.

Not yet checked:

- The reason code a preview refusal carries (Launchpad treats `access_denied` from a
  Greenlight-calling module as "not allowlisted"); the account used was allowlisted.
- A gateway role or results bucket outside `launchpad-*`.
- Spoke workspaces end to end (the credential helper's assumed-role session).
- Regions other than us-east-1, and credentials expiring during a long `apply`.

## When Greenlight is GA

The plugin is a coding-assistant skill: Launchpad runs its scripts as subprocesses
because the service's API model is not in a public SDK yet. Once Greenlight is generally
available and `greenlight` is in boto3:

- The backend calls `AnalyzePolicies`, `SimulatePolicies` and `CheckAction` through
  `app/services/aws_clients.py` like every other service. That removes the subprocess,
  the private AWS config, the `credential_process` helper, uv and the plugin's licence
  question. dogwood stays only if Cedar authoring still needs it locally.
- The inline functions become typed tools (`analyze`, `simulate`, `check`, `propose`,
  `request_change`) with JSON schemas. The command parser shrinks to argument validation
  against the scope.
- Approve and Enforce become Launchpad operations on its own policy records. They reuse
  Gateway governance's policy writes and journal (fresh `updatedAt`, operation records),
  and the confirmation card and one-time code stay as they are.
- The account check becomes a real call (or a documented error code) instead of a
  remembered verdict, and GA Regions replace the `regions` list.
