# Cross-Account Workspaces

A workspace is one `(account, region)` environment the console manages. By
default it lives in the hub's own account, reached with the backend's ambient
credentials. This page covers the other case: a workspace in **another AWS
account**, which the hub reaches by assuming a role there.

Written for the AWS administrator who owns the target ("spoke") account. The
console-side model is in
[architecture.md](architecture.md#workspaces--multi-accountmulti-region-environments).

## How it works

```
hub backend (EC2 instance role / ECS task role)
  └─ sts:AssumeRole  ──ExternalId──▶  arn:aws:iam::<spoke>:role/LaunchpadWorkspaceRole
        └─ every AWS call for that workspace: bootstrap, deploy, invoke, observe
```

The hub holds no long-lived credentials for the spoke. It assumes the role on
first use, with a one-hour session that refreshes itself, and every client it
builds for that workspace is keyed on `(account, region, role)` — so a spoke's
work can never accidentally sign with the hub's own credentials.

> **Updating an existing role.** The permission set grows when a live deployment
> finds a call AgentCore makes with the caller's credentials. Two such additions came
> from a three-region deployment test: the Transaction Search statements (without them
> a fresh region gets no `aws/spans` group and its traces and evaluations are empty)
> and `EvaluationResultLogGroups` (batch evaluation creates its results log group as
> the caller). Re-deploy the stack from the current template to pick them up, then run
> `POST /api/workspaces/{id}/observability/repair` for any workspace already marked
> `ready` with observability unavailable.
>
> Template v3 also grants `s3:PutLifecycleConfiguration` on `launchpad-*` for the session
> output bucket. A workspace that was already `ready` before session output folders existed
> has no such bucket (a re-bootstrap is refused): after updating the stack, run
> `POST /api/workspaces/{id}/agent-files/repair` once.

## Setup

Three steps, in this order, plus an optional access check between the last two.
Registering first is deliberate: the console tells you the two values the stack
needs.

### 1. Register the workspace in the console

**Workspaces → NEW WORKSPACE**, turn on *external account*, and fill in:

| Field | Value |
| --- | --- |
| AWS account | the spoke's 12-digit account id |
| Region | the region to provision in that account |
| Role ARN | `arn:aws:iam::<spoke>:role/LaunchpadWorkspaceRole` (the default name; the account in the ARN must match the account field) |
| External ID | any 2–128 characters of `A-Za-z0-9+=,.@:/_-`. **Keep it** — step 2 needs the same value. |

About SUGGEST: it generates a value for a stack you have **not deployed yet**.
If the spoke role already exists, do not click it — read the existing value out
of the role's trust policy (the `sts:ExternalId` condition) and type that,
because a fresh value cannot match a deployed stack and STS reports the
mismatch as a plain AccessDenied.

The form also shows the **hub role ARN** (read live from
`sts:GetCallerIdentity` and normalized to the `iam:` role form). That is the
only principal the spoke will trust. Copy it.

Registration records the environment and validates the shapes; it makes no AWS
call into the spoke. Nothing is provisioned yet.

### 2. Deploy the role in the spoke account

Template: [`infra/spoke/launchpad-workspace-role.yaml`](../infra/spoke/launchpad-workspace-role.yaml).
Plain CloudFormation, one IAM role plus the customer managed policy attached to it
(`<RoleName>-bedrock-telemetry`), no CDK and no bootstrapped environment needed. The
permissions are split between the role's inline policy and that managed policy only
because IAM caps a role's inline policies at 10240 characters in total;
`infra/tests/test_spoke_template.py` guards both quotas.

```bash
aws cloudformation deploy \
  --template-file infra/spoke/launchpad-workspace-role.yaml \
  --stack-name launchpad-workspace-role \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
      HubRoleArn=arn:aws:iam::<hub>:role/<hub-role> \
      ExternalId=<the same ExternalId you registered> \
  --profile <spoke-admin> --region <any region>
```

IAM is global, so the region of this deployment does not matter — the role
covers every region you register for that account.

The standard template is larger than CloudFormation's 51,200-byte limit for a
template passed inline, so `deploy` needs somewhere to stage it: add
`--s3-bucket <a bucket in the stack's region>` to the command (the CLI uploads the
template and passes a `TemplateURL`), or upload the file in the CloudFormation console
(**Upload a template file**, which stages it in S3 for you). The same applies to the
update command the console prints for an `outdated` stack. The prod template is
smaller and deploys inline.

The stack outputs `RoleArn`; it must equal what you registered in step 1.

### 2b. Check the pair before you provision (optional, one second)

Back in the registration form — or in a fresh one for the same values — click
**TEST ACCESS**. It performs one `sts:AssumeRole` plus `GetCallerIdentity` and
reports either the account it reached or the same diagnostic a failed bootstrap
would print, without recording or provisioning anything. It is the cheapest way
to catch a wrong ExternalId or a trust policy that names the wrong hub, which
otherwise stay invisible until step 3 fails and leaves a registration to purge.

### 3. Run the bootstrap

Back in the console: **Workspaces → the new workspace → RUN BOOTSTRAP**. The
first stage, `validate-access`, assumes the role, checks that the identity it
gets really lives in the declared account, and probes each service the later
stages need — so a permission or trust problem surfaces there rather than
halfway through provisioning. The remaining stages are idempotent and the run
is resumable; a failed run can be resumed after fixing the stack.

When the job reports READY the workspace behaves like any other: create,
deploy, invoke, observe, evaluate. CodeBuild builds run in the spoke account,
per-agent execution roles are created there, and observability queries read the
spoke's CloudWatch in the spoke's region.

## Keeping the spoke stack current

The hub never updates a spoke stack; the spoke account's administrator does. So
that a stale stack shows up before a feature fails with AccessDenied, both
templates tag the role with `launchpad:template-version` and let it `iam:GetRole`
itself (only itself). The hub compares that tag with
`spoke_template.EXPECTED_VERSION`:

- the workspace page (V2 detail, V3 Workspaces) shows a **Role template** row,
  and when the stack is `outdated` a warning with the `aws cloudformation deploy`
  command to run. The command carries no parameter values: `deploy` keeps a
  stack's existing ones, including the ExternalId. **Re-check** reads the tag
  again after the update.
- the bootstrap's `validate-access` stage logs the same verdict as a warning. It
  never fails the stage.

A stack deployed before the tag existed cannot read itself and counts as
`outdated` until its first update.

**Template authors:** any change to a statement, the trust policy or the managed
policy attachment needs a version bump. Bump `EXPECTED_VERSION` in
`backend/app/services/spoke_template.py` and the `launchpad:template-version` tag
in **both** templates, then record the new fingerprints.
`backend/tests/test_spoke_template_version.py` fails with the values to paste
until you do. Comment and description edits do not count. Merge the bump, update
the hubs, then update each spoke stack. Until a spoke is updated, its console
shows the warning, which is the intended prompt.

## Rolling out with StackSets

For many accounts, deploy the same template as a **CloudFormation StackSet**
targeting an OU, with `HubRoleArn` fixed and `ExternalId` either shared or
per-account (as a parameter override). Service-managed permissions and a
delegated administrator are the usual setup; nothing in the template depends on
StackSets specifically.

> Documented, not exercised: this repo's development Organization contains a
> single account, so the StackSets path has never been run end to end here. The
> single-account `aws cloudformation deploy` above has. STS does not check
> Organization membership — the trust policy names one role ARN and one
> ExternalId — so a spoke does not have to be in the same Organization for the
> mechanism to work; Organizations only make the *rollout* manageable.

## Which template

Two templates ship in `infra/spoke/`. They share the trust policy, the parameters and
everything needed to deploy, invoke, observe and evaluate an agent; they differ only in
whether the account can **build**.

| | `launchpad-workspace-role.yaml` | `launchpad-workspace-role-prod.yaml` |
|---|---|---|
| Use for | `dev`, `staging`, any workspace where members create agents | a `prod` workspace that only **receives** releases |
| Builds (CodeBuild) | yes | no: no `codebuild:*`, no PassRole to CodeBuild |
| ECR | create/describe, plus both halves of an artifact copy | create/describe, plus the **receiving** half only (`PutImage`, layer upload); no read-out of layers, no `GetAuthorizationToken` |
| BYOC image from any repo in the account | yes | no: images arrive by promotion into `launchpad-agents`, or the project's repository below it |
| Artifact deletion (`s3:DeleteObject`) | yes | no: released artifacts are the rollback and audit record |
| Session output files cleanup (`s3:DeleteObject` on `launchpad-agent-files-*`) | yes | no: an agent delete cannot remove its output folder here (logged, best-effort); the bucket's 30-day expiry removes it |

Rule of thumb: if a human could reasonably ask this account to build something, use the
standard template; if the only way an agent gets here is a promotion, use the prod
template, and mark the workspace `prod` in the console. Every removed statement is
documented in the prod template's header. Known limit: the workspace bootstrap still
probes CodeBuild, so bootstrapping with the prod role fails at that stage until it learns
to skip it for a receive-only workspace.

## The trust boundary, stated plainly

`LaunchpadWorkspaceRole` is powerful. It creates IAM roles, because Launchpad
provisions a per-agent execution role for every agent it deploys, and it can
pass those roles to AgentCore, CodeBuild and Bedrock. A role that can create and
pass roles can, in principle, escalate within the spoke account.

So the boundary is **not** the permission set. It is:

- **the trust policy** — exactly one principal, the hub's role ARN, and nothing
  else;
- **the ExternalId** — a second factor the hub must present, so a confused
  deputy cannot use the trust on someone else's behalf;
- **name scoping** — every role, bucket, ECR repository, CodeBuild project and
  inline policy the hub touches is `launchpad-*`, and the statements that can be
  ARN-scoped are (IAM, PassRole, S3, ECR, CodeBuild);
- **CloudTrail in the spoke** — every call arrives as
  `launchpad-<account>-<region>`, the role session name the hub uses.

What genuinely cannot be scoped is written into the template statement by
statement, with the reason: the AgentCore and Agent Registry preview APIs (whose
`List*`/`Create*` calls are account-scoped), Cognito (a user pool has no ARN
before it exists), CloudWatch Logs Insights and metrics, and the account-level
X-Ray span destination.

Two statements — `CreateServiceLinkedRoles` and `KmsForAgentCore` — are not
derivable from the hub's code; they come from a least-privilege policy validated
live against the same console. If AgentCore adds a service-linked role, that is
the statement to extend.

### Hub side

If the hub's own role is `AdministratorAccess` (the default for this sample's
deployments), **nothing to do** — it may already assume the spoke role. A
least-privilege hub needs one statement:

```json
{
  "Effect": "Allow",
  "Action": "sts:AssumeRole",
  "Resource": "arn:aws:iam::<spoke>:role/LaunchpadWorkspaceRole"
}
```

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| `workspace.assume_role_failed` (502), or `validate-access` fails naming trust/ExternalId | AccessDenied on AssumeRole. STS reports all three causes identically: the trust policy does not name this hub's role, the ExternalId does not match the stack parameter, or **a role was deleted and recreated** — the trust policy stores the hub role's *unique id*, so a same-named replacement is a different principal. Update the stack after any hub-role replacement. |
| `workspace.role_account_mismatch` (400) at registration | The account inside the role ARN is not the account you typed. One of the two is a typo; nothing was recorded. |
| `validate-access` fails with the account it actually reached | The role exists but lives in a different account than the workspace declares. Re-register with the right pair. |
| `validate-access` refuses the region | That region already hosts another Launchpad deployment (its gateway/memory/registry/user pool/CodeBuild project are not in this workspace's resource map). Pick another region or detach the other install. |
| A later stage fails with a named action | A permission gap in the spoke stack. Add the action, update the stack, resume the bootstrap. |
| A console page fails with `AccessDenied` naming the workspace role, e.g. `bedrock:ListKnowledgeBases` on the knowledge-base page | The spoke stack predates the statement; the template in the repo already grants it. Update the stack from the current template — every stack deployed before 2026-10-28 also gains the `<RoleName>-bedrock-telemetry` managed policy on that update. |
| A stack update fails with `Maximum policy size of 10240 bytes exceeded` | A template whose inline policies outgrew IAM's per-role quota. Move statements into the managed policy; the size test in `infra/tests/test_spoke_template.py` should have caught it. |
| `observability` reads `unavailable · AccessDeniedException`, and Home shows Observability (and so Evaluation) as never lighting up | Turning on Transaction Search creates the `aws/spans` log group under the caller's permissions. The same call also enables Application Signals, which creates a service-linked role and a CloudTrail channel. A stack deployed before the `TransactionSearchLogGroups` and `ApplicationSignalsDiscovery` statements existed lacks `logs:CreateLogGroup` / `logs:CreateLogStream` on that group, plus `application-signals:StartDiscovery` and `cloudtrail:CreateServiceLinkedChannel`. Update the stack. Then re-run only that stage: a READY workspace refuses a new bootstrap job, and the stage is idempotent. Without spans, an evaluation finds nothing to score. |
| An evaluation run fails with `FAS credentials do not have permission to create CloudWatch log groups` | Batch evaluation runs under the caller's credentials and creates its own results group under `/aws/bedrock-agentcore/evaluations/`. A stack deployed before the `EvaluationResultLogs` statement existed cannot do that. Update the stack and start the run again. |
| A long job dies with an AssumeRole error | The session's refresh failed with under ten minutes of validity left, which propagates rather than being swallowed. Fix the cause and resume; the sessions themselves recover automatically. |
| The workspace whose ExternalId was wrong cannot be detached, and its account/region cannot be re-registered | The failed bootstrap left a job row, and the detach guard refuses while any scoped row names the workspace. Use PURGE on its detail view (`POST /api/workspaces/{id}/purge`) — it removes those rows with the registration and frees the slot. Refused for a READY workspace or one that owns agents. |
| `workspace.cross_account_tool_unavailable` (409) | The **browser** tool demo. Its SDK client cannot be given a session, so it can only run under the hub's own credentials. The code-interpreter demo has no such limit. |

Known, deliberate limits:

- Sessions are capped at one hour because the hub is itself an assumed role (role
  chaining), which is why they refresh instead of being issued longer.
- Model prices are refreshed from the hub's region only, so a model first seen in
  a spoke region is priced on its next appearance in the hub.
- LLM calls the hub makes *for itself* — such as the simulated-actor persona in an
  evaluation scenario — run on the hub's own credentials
  in the hub's region, not in the spoke. That is why the spoke role carries no
  `bedrock:InvokeModel`: the agent under test invokes models under its own
  execution role in the spoke, while the harness driving it stays hub-side.
