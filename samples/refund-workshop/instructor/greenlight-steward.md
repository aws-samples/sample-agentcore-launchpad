# Greenlight steward (refund lab, part 3, option 1)

A system preset that runs AWS Greenlight for Agents for the learner inside Launchpad,
so the learner needs no coding assistant of their own. The learner stays the policy
owner: the model proposes, and Approve, Enforce and Switch to enforce run only when
the learner confirms each one in the console.

Naming in the lab guide (lab 4, part 3): **option 1** (做法一) is this console steward
and is the default; **option 2** (做法二) is the plugin on the learner's own computer,
which is optional. This page covers option 1 only; option 2 does not use the steward.

The learner's page is `/v2/greenlight` inside the Refund lab project. Every steward
route needs `perm:project.use`; confirming a change in the refund lab additionally
needs the lab project's `project.write` (the handler checks it, `routers.authorize_confirm`),
so a learner with a role that writes in the lab project confirms without an
administrator account. (A change on any other managed gateway needs `infra` instead:
an administrator once the workspace holds several projects.) A learner who signs in as
the console's `admin` still passes. The owner-of-the-conversation and one-time-code
checks apply to everyone, the admin included.

This page covers the workshop. The feature itself is general (any gateway the console
manages): see the operator guide [`docs/greenlight.md`](../../../docs/greenlight.md).
In the lab, the steward's scope is the refund lab's gateway and engine (the
`refund_lab` scope provider), and the page opens without a `?gateway=` parameter.

Code: `backend/app/greenlight_steward/`, preset `greenlight-steward` in
`backend/app/system_agents/presets.py`, tests `backend/tests/test_greenlight_steward.py`
and `test_greenlight_general.py`.

## What runs where, and as whom

| Part | Where | Identity |
|---|---|---|
| The model loop (GPT-6.1 Sol, `global.openai.gpt-6.1-sol`, Converse; `model_id` overrides it) | AgentCore Harness `greenlight-steward` | the preset's own execution role: model invoke, read of its versioned skill prefix, telemetry, and the event and record actions on its own Memory (`launchpad_greenlight_memory-*`, below). No Greenlight, IAM, CloudWatch-dashboard or AgentCore-control permission. In the workshop it carries `launchpad-permissions-boundary`, which the workshop instance adds to every role the console creates |
| Reading the plugin's `SKILL.md` and `references/*.md` | Launchpad backend (inline function `greenlight_read`) | none (local files) |
| Every Greenlight action (`sh scripts/run …`) | Launchpad backend, as a subprocess in the plugin folder (inline function `greenlight_run`) | the console's own identity: in the workshop the instance's role (session name = instance id) — the same role the learner holds, through the profile `launchpad-greenlight` whose `credential_process` is `app.greenlight_steward.credentials` |
| Approve, Enforce, Switch to enforce, Rollback, Remove, Accept | Launchpad backend, only after `POST /api/greenlight-steward/changes/{id}/confirm` with the change's one-time code, by the conversation's owner | the same console identity; the ledger row `greenlight_changes` records who confirmed, when, the exact command and what it returned |
| Greenlight's simulation-result writes | Greenlight service, through FAS | the caller of `SimulatePolicies` (the console identity) |

The Harness role needs from the boundary model invoke, telemetry and, since the
conversation history, its own Memory: `bedrock-agentcore:CreateEvent`, `GetEvent`,
`ListEvents`, `DeleteEvent`, `ListSessions`, `ListActors`, `RetrieveMemoryRecords`,
`GetMemoryRecord` and `ListMemoryRecords` on
`arn:aws:bedrock-agentcore:<region>:<account>:memory/launchpad_greenlight_memory-*`. A
boundary that does not allow them leaves the harness unable to load or write the
conversation history: write the grant into `launchpad-permissions-boundary` before the
pre-class install, and check it as the section below says. Every Greenlight call is made by
the console identity, whose
permissions the workshop's participant policy already scopes to the lab gateway,
policy engine and `PolicyBuilder-<gateway id>` dashboard: the three Greenlight actions,
that dashboard, CreatePolicy / UpdatePolicy / DeletePolicy / UpdateGateway on the lab's
engine and gateway, and `iam:PassRole` of the lab's gateway role.

Launchpad adds its own scoping on top (`commands.py`, for plugin release 0.2.2 only):
an exact allowlist of actions and of each action's options (unknown, abbreviated and
short options and positional arguments are refused); the sample agent, Strands Box,
access analysis, results-bucket create and exports are refused; `--project-dir`,
`--profile`, `--region`, `--account`, `--input -`, the gateway, its log group and the
results location are fixed; every ARN, Region, account and AgentCore id on the command
line or in the stdin JSON must name the lab's own resources; and the project's saved
settings are read back and checked before every action. The operator guide's
[Security boundary](../../../docs/greenlight.md#security-boundary-and-enabling-prerequisites)
section has the details and what is left to do.

## Conversation history and its Memory

The page lists the conversations on the lab gateway for everyone in the lab project (each
with who started it, its status and a start time), reopens a learner's own unfinished chat,
shows every change on the gateway in a second tab, and keeps a conversation going after its
Runtime session is reclaimed (15 minutes idle): the steward's turns go to a Memory of its own,
`launchpad_greenlight_memory`, short-term events only, kept 90 days. The preset's install job
creates it, so the pre-class install gets it with no extra step; **install or update the preset
after the console is updated** (it shows as skill version 0.3.0). Check on the instance after
the install:

- `GET /api/greenlight-steward/conversations?kind=refund_lab` (with `X-Project: refund-lab`)
  answers `memory: {"wanted": true, "configured": true, "ready": true}`;
- a conversation reopened after more than 15 minutes still answers from its earlier turns.

If the boundary or the console identity denies the Memory, nothing else breaks: the steward is
installed with memory disabled (or its history cannot be written), conversations work, and the
page shows "conversation memory is unavailable". A full **Remove** starts the lab gateway over:
the plugin's project folders of every learner for that gateway move to
`data/greenlight-steward/projects/archive/` and their earlier conversations turn read-only, so
the next chat asks "Approve as version 1" again (`docs/greenlight.md`, "A gateway that starts
over"). Do not delete `projects/archive/`; it is purged after 90 days.

The same Remove also **deletes the lab gateway's `PolicyBuilder-<gateway id>` dashboard**
(`cloudwatch:DeleteDashboards`, that one name, as the console identity, i.e. the participant
policy: check that it allows `DeleteDashboards` on
`arn:aws:cloudwatch::<account>:dashboard/PolicyBuilder-*`, as `PutDashboard` already is). If
that is refused the Remove still counts as done and the Remove card says the dashboard could not
be deleted, with the reason. The learner's wrap-up no longer needs `aws cloudwatch
delete-dashboards` in a terminal; the instructor guide's step can be dropped.

## Results bucket

The plugin needs a results bucket and the participant cannot create
`greenlight-results-<account>-<region>`. The steward fixes it to the console's
artifacts bucket (`launchpad-artifacts-<account>-<region>` on the shared console) with
the key prefix `greenlight/<lab prefix>/`, so results land under
`greenlight/<lab prefix>/simulations/*`. The participant policy already allows `s3:PutObject`, `GetObject`, `GetObjectVersion` and
`ListBucket` on `launchpad-*`, and the bucket is versioned, SSE-S3 and TLS-only. No
lifecycle rule expires these objects; the event's account is reclaimed afterwards.

## Preinstall contract (workshop instance)

What the workshop-side preinstall must provide before the backend starts. The plugin
and dogwood are installed on the instance only; never commit either into this
repository.

| Item | Contract |
|---|---|
| Service user | The backend runs as `ubuntu` (`launchpad-backend.service`: `User=ubuntu`, `EnvironmentFile=/etc/launchpad-auth.env`, `HOME=/home/ubuntu`). Every plugin action runs as that user, with `HOME=/home/ubuntu`. |
| Plugin folder | Release **0.2.2**'s `skills/agent-policies` folder, extracted at an absolute path, e.g. `/opt/greenlight/greenlight-for-agents/0.2.2/skills/agent-policies`. It must contain `VERSION`, `SKILL.md`, `references/*.md` and `scripts/` (with `run`, `pyproject.toml`, `uv.lock`). The backend refuses a folder without `SKILL.md` and `scripts/run`, and refuses to run a release whose `VERSION` is not `0.2.2` or whose `scripts/` tree differs from the reviewed one (status `plugin.verified` false) unless `allow_unverified_plugin` is set. Owner `root:root`, directories `0755`, files `0644`: `ubuntu` only reads it, and the plugin writes nothing into it. Verify the release zip's sha256 before extracting. |
| uv | On `ubuntu`'s PATH as `/usr/local/bin/uv` (the template's `UV_INSTALL_DIR=/usr/local/bin` install already does this). The plugin's actions run through `uv run --project scripts --frozen`, so uv must support `uv python find --project` and `--frozen`; any current uv does. |
| Python | 3.11 or later that uv can find; Ubuntu 24.04's `python3` (3.12) is enough. uv prefers a Python it manages when one is in its store: on a test event's instance the plugin's venv used CPython 3.13.18 that way. |
| Plugin dependencies | Prewarm once, as `ubuntu`, so the first learner turn does not download them: `sudo -iu ubuntu sh -c 'cd <plugin folder> && sh scripts/run project.config show --project-dir "$(mktemp -d)"'`. It installs the locked packages (boto3, pypdf) into `/home/ubuntu/.cache/uv` (or `UV_CACHE_DIR` when the unit sets it) and makes no AWS call; it prints `{"path": ..., "saved": false}`. |
| dogwood CLI | `dogwood-cli` 1.1.0, built with `cargo +1.97.1 install --locked --root <root> dogwood-cli@1.1.0` (no prebuilt binary; about 135 s with 4 jobs). Executable by `ubuntu`, and `<path> --version` must print 1.1.x within 10 s. Put it at `/home/ubuntu/policy-builder-deps/bin/dogwood` (the plugin finds it there by itself), or anywhere and name it in `dogwood` below. Rust itself is not needed at run time. The workshop instance has no Rust (gcc and make are there): install it first as `ubuntu`, `curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain 1.97.1 --no-modify-path` (about 6 s), then `. ~/.cargo/env` and the `cargo install` (2 min 18 s with `--jobs 4` on a test event's instance; `~/.rustup` and `~/.cargo` take about 790 MB and can be removed afterwards). |
| AWS CLI | Not needed by the steward: the plugin uses it only to sign in (`aws login`), which the steward refuses. The instance's AWS CLI v2 can stay as it is. |
| Backend env | One line appended to `/etc/launchpad-auth.env` (mode `0600`), after `LAUNCHPAD_REFUND_WORKSHOP`, in the same quoting: `LAUNCHPAD_GREENLIGHT_STEWARD='{"plugin_dir":"/opt/greenlight/greenlight-for-agents/0.2.2/skills/agent-policies","dogwood":"/home/ubuntu/policy-builder-deps/bin/dogwood"}'`. Optional keys: `uv` (full path; else `uv` on PATH) and `model_id` (else GPT-6.1 Sol). Then `systemctl restart launchpad-backend`. |
| Not to set | No AWS credentials, profiles or `AWS_*` variables for the plugin: the backend writes the plugin's project folders under `<repo>/data/greenlight-steward/projects/` (one per scope and learner, `0700`) and its private AWS config and helper settings under `<repo>/data/greenlight-steward/private/` (`0700`, files `0600`), owned by `ubuntu`, and signs through the console's own identity. |

After the restart, `GET /api/greenlight-steward` with `X-Project: refund-lab` answers
`{"enabled": true, "installed": false, "plugin": {"version": "0.2.2", "verified": true,
...}, ...}`; an administrator then installs the preset from System presets.

## Before an event

- The preview Region list defaults to `us-east-1` (`regions` in the setting). An event
  in us-west-2 shows "not available in us-west-2" on the page until the operator adds
  `"regions": ["us-east-1", "us-west-2"]`, and does that only once Greenlight answers
  there for the event's accounts.

- The preset's default model is GPT-6.1 Sol (`global.openai.gpt-6.1-sol`, an AWS
  Marketplace model), which the workshop's boundary and participant policy already
  allow the participant to subscribe to. Another `model_id` needs its product in those
  lists or a subscription made ahead of the event.
- **Subscribe the account to GPT-6.1 Sol before the first turn.** The preset's execution
  role carries no `aws-marketplace` permission, so its first ConverseStream cannot
  complete the account's subscription: in a test event the turn failed with
  "not authorized to perform the required AWS Marketplace actions", and Bedrock then
  refused the model for the whole account for about five minutes after each failed
  attempt. One Converse call as the participant (the instance role) completes it, for
  example in the preinstall: `aws bedrock-runtime converse --model-id
  global.openai.gpt-6.1-sol --messages '[{"role":"user","content":[{"text":"OK"}]}]'`.
  `aws bedrock get-foundation-model-availability --model-id openai.gpt-6.1-sol` shows
  `agreementAvailability.status` `AVAILABLE` once it is done.
- The account needs Greenlight preview access (only allowlisted accounts may call it).

## Checked in a test event (us-east-1)

- `CreateHarness` accepts the preset with `allowedTools: []` and its skill bundle, and
  the invoke-time inline functions are honoured.
- GPT-6.1 Sol drove onboard, Analyze / Simulate / Verify, Approve, Enforce, Switch to
  enforce and Remove on the lab gateway, each change through its confirmation card;
  the three refund requests then got the gateway decisions of the lab table.
- Greenlight's FAS write into `greenlight/<lab prefix>/simulations/` was accepted.
- No step called `access-analyzer:CheckNoNewAccess`; the generated policies were
  gateway-scoped, so `ManageAdminPolicy` was not needed; `UpdateGateway` passed the
  lab's gateway role.
- Turns of up to about two minutes streamed through CloudFront, and Enforce, Switch to
  enforce and Remove (11 to 27 s) finished on the background thread while the page
  polled `GET /api/greenlight-steward/changes/{id}`.

## Still open

- The stricter command checks of this revision (exact options, saved-settings check,
  per-learner project folders, plan-derived change kinds) were checked offline only;
  run one test event through the whole flow before relying on them.
- us-west-2 (or any Region other than us-east-1).
- Credentials that expire during a long `apply` (the helper returns the instance role's
  credentials, valid for hours; no apply came near that).
