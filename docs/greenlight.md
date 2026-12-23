# AWS Greenlight for Agents in Launchpad (operator guide)

Launchpad can run AWS Greenlight for Agents for any AgentCore Gateway it manages: a
user describes a rule in plain language, the `greenlight-steward` preset turns it into
Cedar policies with Greenlight (Analyze, Simulate, Verify), and the user approves,
enforces and switches the gateway's engine to enforce. The model only proposes. Every
Approve, Enforce, Switch to enforce, Rollback, Remove and Accept runs only when the user
confirms it in the console with a one-time code that the model never sees.

It is **off by default** and stays off until an operator installs the plugin and names
it in the settings. Outside a workshop account, also turn on [the isolation](#running-the-plugin-isolated)
and, unless every member who holds `project.use` may change gateway policies,
`admin_only`. Nothing in this repository contains the plugin or the dogwood CLI.
AWS Greenlight for Agents is a **preview** service: its plugin, its commands and the way
it is distributed can change, and this guide follows plugin release **0.2.2**, the one
Launchpad's checks were written and reviewed for. Read [Security boundary and enabling
prerequisites](#security-boundary-and-enabling-prerequisites) before you turn it on
anywhere but a workshop account.

The refund workshop uses the same feature with its own scope; its instructor page is
[`samples/refund-workshop/instructor/greenlight-steward.md`](../samples/refund-workshop/instructor/greenlight-steward.md).
In the lab guide this steward is option 1 (做法一, the default); option 2 (做法二, optional)
is the plugin on the learner's own computer.

## How it works

| Part | Where | Identity |
|---|---|---|
| The model loop (`greenlight-steward`, default `global.openai.gpt-6.1-sol`, no shell, no file tools; short-term memory in its own Memory, below) | AgentCore Harness | the preset's own execution role: model invoke, read of its versioned skill prefix, telemetry, and `CreateEvent` / `GetEvent` / `ListEvents` / `DeleteEvent` / `ListSessions` / `ListActors` and the record reads on its own Memory only. No Greenlight, IAM, dashboard or AgentCore-control permission |
| Reading the plugin's `SKILL.md` and `references/*.md` | Launchpad backend (inline function `greenlight_read`) | none (local files) |
| Every Greenlight action (`sh scripts/run …`) | Launchpad backend, as a subprocess in the plugin folder (inline function `greenlight_run`) | the console's identity for the conversation's workspace: the hub's own credentials, or the spoke role it assumes for a cross-account workspace. The plugin signs with the private profile `launchpad-greenlight`, whose `credential_process` is `app.greenlight_steward.credentials` |
| Approve, Enforce, Switch to enforce, Rollback, Remove, Accept | Launchpad backend, only after `POST /api/greenlight-steward/changes/{id}/confirm` with the change's code, by the conversation's owner | the same console identity; the `greenlight_changes` ledger row records who confirmed, when, the exact command and what it returned |
| Greenlight's simulation-result writes | the Greenlight service, through FAS | the caller of `SimulatePolicies` (the console identity) |

CloudTrail shows the console identity. Who confirmed each change is in the Launchpad
ledger.

That is the default (and the workshop's) setup. With
[`isolation`](#running-the-plugin-isolated) set, the plugin instead runs in an
operating-system sandbox and signs as the dedicated plugin role, narrowed to the
conversation's scope: CloudTrail then shows that role, with a session name that starts
`greenlight-`, and there is no `credential_process`.

### Scope

A conversation acts on exactly one scope, re-read before every turn and every
confirmation:

- **A managed gateway** (opened from **Gateway governance** → the gateway → **Greenlight**):
  an MCP Gateway in the workspace's account and Region that carries Launchpad's Manage
  tags and has a policy engine attached. The scope is that gateway and its sub-resources,
  that engine and its policies, the Lambda functions its targets invoke, its execution
  role (passed by Switch to enforce), the `PolicyBuilder-<gateway id>` dashboard, the
  results location and the gateway's log groups: the conventional
  `/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/<gateway id>` plus every
  group its APPLICATION_LOGS are delivered to in the workspace's account and Region
  (read with `DescribeDeliverySources`, `DescribeDeliveries` and
  `GetDeliveryDestination` each time the scope is resolved: opening a conversation,
  every turn and every confirmation, so an account with many deliveries pays a few
  paginated reads each time). If that read fails, a warning is logged and only the
  conventional name applies for that request; a saved log group the read would have
  found is then reported as "could not be checked, try again", not as out of scope. If the gateway's engine changes, the conversation is
  refused, and you open a new one.
- **The refund lab** (in the lab project): the workshop's gateway and engine, plus the
  lab's own `rw90-…` roles, functions, buckets, runtime, knowledge base and AWS Context
  reads.

Every ARN, Region, account, gateway and engine id the model writes, on the command line
or in the stdin JSON, must belong to the active scope, and each plugin action takes only
the options Launchpad lists for it. How that works is in [Security
boundary](#security-boundary-and-enabling-prerequisites).

## Enabling it

1. **Fetch the plugin yourself.** Its licence (`LicenseRef-AWS-Intellectual-Property`)
   forbids redistribution, so Launchpad cannot ship it. Install release **0.2.2** as the
   [AWS Greenlight for Agents documentation](https://docs.aws.amazon.com/greenlight/)
   describes (a preview: the download and install steps can change), verify its
   checksum, and extract it outside this repository, for example to
   `/opt/greenlight/greenlight-for-agents/0.2.2/`. The backend needs its
   `skills/agent-policies` folder (`VERSION`, `SKILL.md`, `references/`, `scripts/`).
   Make it readable by the backend's service user; it can be read-only, because the
   plugin writes nothing there. The backend checks that `VERSION` is `0.2.2` and that
   the `scripts/` tree is the reviewed one (its SHA-256, `binding.PLUGIN_SCRIPTS_SHA256`);
   another release is refused (below).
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
   | `model_id` | the preset's model (default: the `greenlight_steward_model_id` model role, `global.openai.gpt-6.1-sol`, env `LAUNCHPAD_GREENLIGHT_STEWARD_MODEL_ID`) |
   | `results_bucket`, `results_prefix` | the results location (below) |
   | `regions` | the Regions the preview may be used in (default `["us-east-1"]`) |
   | `accounts` | optional: the accounts known to be on the preview allowlist |
   | `allow_unverified_plugin` | `true` runs a plugin release other than 0.2.2 (default `false`). The page shows a warning while it is set; the command checks were not written for that release |
   | `isolation` | `{"role_arn": "..."}`: run the plugin in an OS sandbox with narrowed credentials ([below](#running-the-plugin-isolated)). Optional `launcher` and `socket` (defaults `/usr/local/libexec/launchpad-greenlight/launcher` and `/run/launchpad-greenlight/launcher.sock`, where the installer puts them). Absent (the default): off |
   | `admin_only` | `true` lets only administrators use the steward: opening, turns, history, changes and confirmations (default `false`) |
   | `members_read` | `true` lets members read the Greenlight page and operate nothing ([below](#members-read-only)). Default `false`. Valid only together with `admin_only: true`; on its own it is an invalid setting, which turns Greenlight off |

   Example:

   ```
   LAUNCHPAD_GREENLIGHT_STEWARD='{"plugin_dir":"/opt/greenlight/greenlight-for-agents/0.2.2/skills/agent-policies","dogwood":"/opt/policy-builder-deps/bin/dogwood"}'
   ```

5. **Model access.** The preset's execution role has no `aws-marketplace` permission, so
   it cannot complete the account's Marketplace subscription to its model on first use.
   Subscribe the account first, for example with one `aws bedrock-runtime converse` call
   to the model as an identity that may subscribe; until then every turn fails with
   "not authorized to perform the required AWS Marketplace actions".
6. Restart the backend. An administrator installs **AWS Greenlight steward** from System
   presets. It is listed only once step 4 holds. `GET /api/greenlight-steward` reports
   `plugin: {installed, version, verified, usable, reason, expected_version}`; while
   `usable` is false (another release, `reason` `version` or `scripts_changed`) every
   other Greenlight route answers `409 greenlight_steward.plugin_unverified`.

Do not give the plugin AWS credentials, profiles or `AWS_*` variables. The backend
writes the plugin's project folders under `data/greenlight-steward/projects/` (one per
scope and conversation owner, `0700`) and its private AWS config and credential-helper
settings under `data/greenlight-steward/private/` (`0700` / `0600`), outside every
project folder.

The backend checks the plugin folder once per `VERSION` file and `scripts/` folder
change time and caches the result. **Restart the backend after you change anything in
the plugin folder** (a new release, an edited file), so the check runs again.

**Upgrading from a preview build of this feature.** Builds before the review kept one
project folder per scope directly under `data/greenlight-steward/`
(`<account>-<region>-<scope>/`, each with its own `aws-config`). This build uses
`data/greenlight-steward/projects/<account>-<region>-<scope>-<owner>/` and
`data/greenlight-steward/private/`, and never reads or removes the old folders. Policies
an old folder deployed belong to a plugin project id the new folders do not know, so the
new build shows them as another project's policies. Nothing cleans this up
automatically. On a host that ran the old build:

1. **Before upgrading**, in the old build, run Remove (or Rollback) for every gateway it
   deployed to, so no policy of an old project stays on a gateway.
2. Upgrade and restart the backend.
3. As the backend's service user, from the repository root, list the old folders. They
   are the direct children of `data/greenlight-steward/` other than `projects` and
   `private`:

   ```
   find data/greenlight-steward -mindepth 1 -maxdepth 1 -type d ! -name projects ! -name private
   ```

4. Check that each one is an old project folder (it holds `.greenlight/` and
   `aws-config`), then delete those folders, and only those:

   ```
   find data/greenlight-steward -mindepth 1 -maxdepth 1 -type d ! -name projects ! -name private -exec rm -r -- {} +
   ```

   Do not delete `projects/` or `private/`: they hold the current conversations' plugin
   state and the private AWS config. (`projects/archive/` is Launchpad's own: see [A gateway
   that starts over](#a-gateway-that-starts-over).)

If you skipped step 1, the old project's policies stay on the gateway after the
folders are gone. Remove them on the governance page (they are named with the old
project's `pb_<id>_` prefix), or, before deleting the folders, run the old build again
and Remove from there. On a host that never ran the old build there is nothing to do.

## Running the plugin isolated

`isolation` is off unless you set it, and a workshop needs none of this. It meets
conditions 1-3 of [Before you enable it outside a
workshop](#before-you-enable-it-outside-a-workshop), and condition 4 for the plugin.

**What a run looks like.** For every plugin action the backend:

1. assumes the plugin role (`sts:AssumeRole`, 25 minutes; the run limit is 15, and role
   chaining allows an hour at most) with a session policy limited to the conversation's
   gateway, policy engine and policies, results prefix, the gateway's log groups, the
   gateway role (read), the Greenlight actions, `ListGateways` and the log delivery reads.
   **Only a change you confirmed** (an apply or accept run by its card) also gets the
   write permissions: creating, updating and deleting policies, `UpdateGateway`,
   `InvokeGateway`, `PassRole` on the gateway role and the `PolicyBuilder-<gateway id>`
   dashboard. Every other action, Analyze and Simulate included, cannot change the gateway
   or its policies, whatever it does;
2. asks the root-owned launcher over a Unix socket that only the backend's user may open.
   systemd starts one root instance of it per connection, which checks the caller's user
   id, takes one request and starts one transient unit for the plugin: its own system
   user, no capabilities, `NoNewPrivileges`, its own user namespace and PID namespace (so
   one run can neither read nor signal another), a filesystem that holds only `/usr`, a
   few files of `/etc`, the plugin and the tools (read-only), a private `/tmp` and this
   conversation's project folder (the only writable path that persists); no `AF_UNIX`
   sockets, no listening socket; and `IPAddressDeny` for loopback, link-local
   (`169.254.169.254` among them), `fd00:ec2::/32` and the host's own addresses. The one
   exception to the filter is DNS: the upstream servers `systemd-resolved` itself uses
   (never `127.0.0.53`, any loopback or an address of this host, since an allowed address
   is allowed on every port). With no such server the run is refused;
3. inside that unit, before the plugin starts, a preflight checks that it runs as the
   sandbox user without privileges, that the ledger, `~/.aws`, the settings file and the
   private folder cannot be read, that no other project folder is visible, that it cannot
   listen, that both metadata addresses cannot be reached, and that it cannot reach the
   listeners the launcher opens outside it on `127.0.0.1`, `127.0.0.53`, `127.0.0.54`,
   `::1` and each address of the host (`0.0.0.0` and `::` are tried too). Then it `exec`s
   the plugin command, with only the temporary credentials.

On a systemd older than 257 there is no `PrivatePIDs=`: the host then runs one plugin
action at a time (a second one waits up to a minute, then is refused), so that no run has
another to signal.

**The backend gains no privilege.** There is no `sudo` and no setuid program: the backend
may run with `NoNewPrivileges=yes` and `ProtectSystem=full`. What reaches root is one
request on the socket, and the launcher takes from it only a project folder directly under
the installed projects folder, a `sh scripts/run …` command, the Region, the time limit and
the temporary credentials. The user, the paths, the unit's settings and the plugin folder
come from root's own configuration. Credentials travel on the socket and in root-written
files under `/run`, never on a command line, in an environment or in the journal.

**When a run ends.** The whole unit is stopped at the 15-minute limit, past 4 MiB of
output, when the backend closes the connection (it gave up, stopped or restarted) and when
the launcher's own instance is stopped. A run cut off after it started reads like a
timeout: what it changed is not known, and the change card says so. A backend that stops
while a turn is still streaming first waits for the request, up to systemd's stop timeout
(90 seconds by default), and the plugin keeps running until the backend process ends.

The project folder is lent to the sandbox user for the run and handed back after it, once
the unit is gone; symlinks, hard links, FIFOs and other special files a run leaves behind,
and anything nested deeper than 64 folders, are removed, so the backend never follows one.
Root changes only what the backend's or the sandbox's user owns: a folder holding anyone
else's file is refused as it is. The command allowlist, one-time codes, plugin pinning and
output masking are the same as without isolation.

**One engine, one gateway.** The credentials cover the whole policy engine, so with
`isolation` on, a gateway whose engine is also attached to another gateway is refused
(409 `greenlight_steward.engine_shared`, naming the others). Attach an engine of its own
to it. Without `isolation` this is as before.

**It fails closed.** A launcher that is missing, not root-owned, not this release's or
not reachable, a caller that is not the installed backend user, a plugin folder or
projects folder other than the installed one, no usable DNS server, a preflight check that
fails, a role that cannot be assumed or a session policy over 2048 characters refuses
the action (`reason: isolation_failed`). The unisolated path is never used while
`isolation` is set. `GET /api/greenlight-steward` reports
`isolation: {configured, ready, reason, credentials}`; while `ready` is false, opening
a conversation, turns and confirmations answer 409
`greenlight_steward.isolation_unavailable` and both consoles say why. An invalid
`isolation` value turns Greenlight off.

### Requirements

- Linux with systemd 255 or newer, cgroup v2 and `ip`. Tested on aarch64 with systemd 259
  (Ubuntu 26.04, Python 3.14) and systemd 255 (Ubuntu 24.04, Python 3.12).
- A same-account workspace and a managed gateway. The role template does not cover the
  refund lab's extra reads; leave `isolation` unset in a workshop.
- A DNS server that is not on this host. On Ubuntu the sandbox uses the servers behind
  the `systemd-resolved` stub (`/run/systemd/resolve/resolv.conf`); a host whose only
  resolver is local (dnsmasq, unbound) is refused.
- The backend runs as one fixed user (not `root`, not `DynamicUser`), and its service unit
  must allow `AF_UNIX` and not hide `/run`. `NoNewPrivileges=yes` and `ProtectSystem=full`
  are fine. `verify` checks these.
- The plugin folder is world-readable (`chmod a+rX`) and not under `/tmp`.
- uv, dogwood and Python 3.11+ at `/usr/bin/python3`. The installer downloads the
  plugin's locked packages from PyPI once, as root, verified by their hashes and as wheels
  only (`--no-build`: nothing from the index is built or run as root).
- The results bucket uses SSE-S3 (a KMS-encrypted bucket is not covered by the role).

### Set up

1. **IAM.** Create the plugin role from
   [`infra/greenlight/plugin-role.yaml`](../infra/greenlight/plugin-role.yaml). It trusts
   only the console's role; no existing role changes.

   ```
   aws cloudformation deploy --region <region> --stack-name launchpad-greenlight-plugin \
     --template-file infra/greenlight/plugin-role.yaml --capabilities CAPABILITY_NAMED_IAM \
     --parameter-overrides ConsoleRoleArn=<the backend's role ARN> \
       ResultsBucketName=<artifacts bucket, or results_bucket>
   ```

   The console's role needs `sts:AssumeRole` on it (an administrator role already has
   it; otherwise add it for that one ARN).
2. **Check what root is about to trust.** `install` copies the launcher and this script's
   unit text from the checkout, and copies or runs `uv`, dogwood and the plugin's lock
   file, all as root. Anyone who can change one of them before you run it gets root, and
   the backend's user can usually change the checkout and its own `~/.local/bin/uv`.
   Keep the plugin, `uv` and dogwood in root-owned folders, and before every `install`
   (the first and each upgrade) check the checkout is the reviewed commit and clean:

   ```
   git -c safe.directory="$PWD" status --porcelain      # must print nothing
   git -c safe.directory="$PWD" rev-parse HEAD          # must be the release you reviewed
   ```

   `install` warns about each of these that someone other than root can change. A
   "differs, run install again" message is not by itself a reason to run it: check why it
   differs first.
3. **Host.** Review what it will do, then do it (from the repository root):

   ```
   sudo /usr/bin/python3 -I scripts/greenlight_isolation.py install --dry-run \
     --plugin-dir <plugin>/skills/agent-policies --dogwood <dogwood> --uv <uv> \
     --backend-user <the backend's user>
   sudo /usr/bin/python3 -I scripts/greenlight_isolation.py install \
     --plugin-dir <plugin>/skills/agent-policies --dogwood <dogwood> --uv <uv> \
     --backend-user <the backend's user>
   sudo /usr/bin/python3 -I scripts/greenlight_isolation.py verify --region <region> \
     --backend-unit launchpad-backend
   ```

   `install` creates the system user `lp-greenlight`,
   `/usr/local/libexec/launchpad-greenlight`, `/opt/launchpad-greenlight`,
   `/var/lib/launchpad-greenlight`, `/etc/launchpad-greenlight`, the units
   `launchpad-greenlight.socket` and `launchpad-greenlight@.service`, and starts the
   socket. It can be run again (an upgrade): it stops the socket while it rebuilds, and a
   run that fails can simply be repeated once its cause is fixed. It changes no firewall,
   sudo rule, existing service or existing file, and the backend's unit needs no change. `--projects-dir` names the
   projects folder when the backend's data is not under this checkout.
4. **Settings**, then restart the backend:

   ```
   LAUNCHPAD_GREENLIGHT_STEWARD='{"plugin_dir":"<plugin>/skills/agent-policies","admin_only":true,
     "isolation":{"role_arn":"arn:aws:iam::<account>:role/launchpad-greenlight-plugin"}}'
   ```

5. **Verify.** `verify` compares the installed files with the checkout, reads the backend
   unit's restrictions, and then runs the sandbox's self-check as the backend's user under
   those restrictions, over the socket. It names what is wrong. The running backend checks
   the same way: `GET /api/greenlight-steward` must report `isolation.ready: true`; after the first
   plugin action, `isolation.credentials` is `ok`.

**After an upgrade** of Launchpad or of the plugin, or after moving the checkout, run
`install` again: the backend refuses a launcher that differs from its own. Running
`install` again interrupts an action in progress, whose change then reads as unknown.

**When something is wrong**, the reason is in `isolation.reason` and in `verify`'s output;
the launcher's own messages are in `journalctl -u 'launchpad-greenlight@*'`.

### Undo

Remove `isolation` from the settings and restart (the plugin then runs unisolated, so
remove `plugin_dir` as well outside a workshop), then:

```
sudo /usr/bin/python3 -I scripts/greenlight_isolation.py uninstall
aws cloudformation delete-stack --region <region> --stack-name launchpad-greenlight-plugin
```

`uninstall` stops the socket, gives project folders a killed run left with the sandbox
user back to the backend's user, then removes the user (it keeps the user, and says so, if
a folder could not be handed back).

### What the isolation does not do

- The sandbox reaches the rest of the network (AWS endpoints, and anything else the host
  can reach except the denied ranges). Add `--deny <address or CIDR>` (repeatable) at
  install for internal services the plugin must not reach.
- While a confirmed change runs, the plugin holds that gateway's write permissions for up
  to 25 minutes, and the network outside the denied ranges is open, so a malicious plugin
  could use them from elsewhere. IAM cannot limit `UpdateGateway` by field: within that one
  gateway it could change the authorizer or add interceptors. No `aws:SourceIp` /
  `aws:SourceVpc` condition is set on the role: SimulatePolicies writes its results with a
  forwarded request from the service (FAS), which such a condition would refuse.
- On a systemd built without BPF support (Ubuntu 24.04's is) `SocketBindDeny=` has no
  effect: the plugin still cannot listen, but it can bind a free port above 1023 for as
  long as it runs, which could keep a service from starting on it. Ubuntu 26.04's systemd
  refuses the bind too.
- The plugin sees the host's TCP connection table (`/proc/self/net/tcp`): addresses and
  ports of the host's connections, not their content.
- A gateway with very long names and many custom log deliveries can exceed the 2048
  characters of a session policy and then never runs isolated: with 48-character gateway
  and engine names and a 64-character role name, three custom log groups still fit, four
  may not.
- The plugin may list object names (not read them) in the whole results bucket, which by
  default is the workspace's artifacts bucket. Set `results_bucket` to a bucket of its own
  (and pass it as `ResultsBucketName`) if those names matter.
- `ListGateways` and the log delivery reads cannot be limited to a resource, so the
  plugin sees other gateways' names and ids (not their details), and the onboarding's
  survey of other gateways that share tools reports access denied.
- The backend itself still reads the project folder and the plugin's instruction files.

## Conversation history

The page lists the conversations on **its gateway**, newest activity first, to everyone who
can use the steward there (within the current project). Each entry shows when it started,
**who started it** and a status. Its title is the first user question and cannot be edited.

| Status | Derived from the conversation's changes |
|---|---|
| Awaiting confirmation (待确认) | a change still waits for the user's confirmation (inside its 30 minutes) |
| Completed (已完成) | otherwise, the last change that ran closed the plugin's run (`result.run.closed`) |
| In progress (进行中) | anything else. There is no "abandoned" state |

**Read-only.** A conversation can be read, not continued, when its gateway started over
(below) or when somebody else started it: no new turn runs and no card is confirmed. **Completed
is a label, not a lock**: your own completed conversation stays open, because an apply that
closes the plugin's run only changes its status, and the lab does Approve, a policy-level
Enforce and Switch to enforce in one chat. The page still reopens by itself only an awaiting or
in-progress conversation of yours (below), never a completed one.

**Without a gateway.** Opened from the menu, the page lists the current project's
conversations on **every** gateway, most recently active first: title, gateway ID, who started
it, when, its status, and whether its gateway started over. An entry opens its gateway's page
at that conversation. A new conversation still starts from a gateway in Gateway governance,
which the page links to. The list is the console's own records, so it makes no AWS call:

- it shows the gateway's ID, not its name, and keeps the conversations of a gateway that
  Greenlight can no longer act on (next paragraph);
- it shows at most the 100 most recently active conversations, and says so when there are more;
- a conversation that is being deleted is not in it, and neither is a deleted conversation's
  change card (**All changes on this gateway** still has it);
- refund lab conversations are not in it: they are on no managed gateway. In the lab's own
  project the page opens the lab, as before.

**A gateway that is not available any more.** Its conversations stay readable. That is a
gateway that was deleted, is no longer managed, is not an MCP gateway of this workspace, has no
policy engine attached, or (with [`isolation`](#running-the-plugin-isolated)) shares its
engine with another gateway. When the URL names a conversation, whoever operates Greenlight
then reads the history, the conversation and its changes from the console's own records, and
the page says that the gateway is not available here and why. Nothing can be started, continued,
confirmed or rejected; the person who started a conversation can still delete it. Without a
conversation in the URL the page only says what is wrong with the gateway. When AWS refuses,
throttles or does not answer, the page says that instead, with **Retry**: it says nothing
about the gateway. A member who may only read is not affected, because their page never asks
for the gateway.

**Opening a gateway's page.** A `?conversation=` in the URL wins. Otherwise the page reopens
your own most recent conversation on this gateway that is awaiting confirmation or in progress and had
activity in the last 24 hours; otherwise it starts fresh. **New chat** is always there.

**Changes.** The right panel shows the current conversation's changes, plus **All changes on
this gateway**: every conversation's changes, newest first, each card with **View
conversation**. A card whose conversation was deleted stays, without the link.

**Tool calls** are stored in the transcript, one row per call: its name and whether it worked,
never its output. A reopened conversation looks like the live thread; a conversation from
before this feature shows text only.

**Delete and retention.** The member who started a conversation can delete it; that also
deletes its Memory events. AgentCore takes 5 `DeleteEvent` calls a second per actor and
session, and a few turns already write a few hundred events, so deletes are paced and a
throttled one is retried. A delete request works for about 10 seconds; what is left then
goes on in the background while the conversation is already gone from the page (the answer
says `pending: true`). Its ledger row stays until no event is left, so a restart, or the
hourly retention task after a failure, goes on where it stopped. Every conversation, including the ones from before this feature, is
deleted **90 days after its last activity** (an hourly scheduler task, `greenlight.retention`).
Change cards and the audit records stay.

### Conversation memory

A Runtime session is reclaimed after the default 15 minutes idle (8 hours at the longest) and
the model's context goes with it. So the steward's turns are written to a **Memory of its own**,
`launchpad_greenlight_memory` in the workspace's account and Region: short-term events only, no
long-term strategy, events kept 90 days. It is never the workspace-shared Memory (that one
carries long-term strategies and keeps events 30 days). The Harness loads the stored history
when the same session id is invoked again, so a conversation reopened from the history goes on
where it stopped.

- **Created by the preset's install or repair job.** An administrator installs or updates the
  preset as before (System presets; the update appears as the preset's skill version 0.3.0); the
  job creates the Memory if the workspace has none, records its id in the workspace resource map
  (`greenlight_memory_id`, `greenlight_memory_arn`), and scopes the execution role's memory grant
  to exactly it. A workshop's pre-class install gets it the same way.
- **What the Memory holds.** The Harness writes the model's whole context there (messages,
  tool calls and their results), not just the text the page shows, so it can rebuild the
  session. The transcript in the ledger keeps only a tool's name and whether it worked. The
  events go when the conversation is deleted, and at the latest after 90 days.
- **A conversation that began before the Memory** has no events there. It can be continued; once
  its session is reclaimed the page says "The assistant doesn't remember the earlier part of this
  conversation".
- **If the Memory is missing or cannot be used** (it could not be created, the role or a
  permissions boundary denies it, it was deleted) the steward still works: the harness is deployed
  with memory disabled, conversations just cannot resume after a reclaim, and the page shows a
  non-blocking notice. Deleting a conversation whose Memory is gone still succeeds; any other
  failure to delete its events (throttling aside, which is waited out) keeps the conversation
  so it can be retried. One that fails after the page already dropped the conversation is
  retried by the retention task.
- **Rolling back** to a release without the background delete ignores its mark: a
  conversation whose delete was still pending is listed again, with what is left of its
  history, until the console is upgraded again. Before a rollback, check that the restart
  inventory lists no `greenlight_deletion`.
- **Permissions.** The console identity needs `bedrock-agentcore:CreateMemory`, `GetMemory`,
  `ListMemories`, `UpdateMemory` and `TagResource` (control plane) and `ListEvents` / `DeleteEvent`
  (data plane) for the steward's Memory; the workshop participant policy and the spoke role
  already allow `bedrock-agentcore:*`. The execution role gets `CreateEvent`, `GetEvent`,
  `ListEvents`, `DeleteEvent`, `ListSessions`, `ListActors`, `RetrieveMemoryRecords`,
  `GetMemoryRecord` and `ListMemoryRecords` on `memory/<steward memory id>` only. **A permissions
  boundary on that role must allow the same actions on `memory/launchpad_greenlight_memory-*`**,
  or the harness cannot load or write the history (see the workshop page).
- Uninstalling the preset leaves the Memory (its events expire on their own, and it is reused by a
  reinstall); `scripts/teardown.py` deletes `launchpad_greenlight_memory-*` with the shared memory.

## A gateway that starts over

The plugin decides whether to ask "Approve as version N?" from the version it saved in the
**project folder** (`data/greenlight-steward/projects/<account>-<region>-<gateway>-<owner>/`).
A full Remove deletes every policy of the project from the gateway but used to leave that
folder, so the next conversation asked for "version 2" on a gateway with no policy.

After a **full Remove has run** (the change ran with exit code 0, and its plan is a `remove` or
`reset` plan that creates or updates nothing; checked against real 0.2.2 plans: a Remove is one `engineMode` and a `delete` per policy, a `reset` has no changes), Launchpad:

1. **moves** the project folders of **every owner** on that gateway (not only the member who ran
   Remove) to `data/greenlight-steward/projects/archive/<folder name>-<UTC timestamp>` (for
   example `…-20261221T030405Z`), so the next conversation starts from version 0 and asks Approve
   again. They are moved, not deleted, and purged after 90 days with the conversation retention;
2. marks every conversation on that gateway that began before the reset **read-only**, with the
   notice "This gateway has started over; this conversation is read-only". Conversations opened
   afterwards are not affected;
3. **deletes the CloudWatch dashboard** the plugin made for the gateway, `PolicyBuilder-<gateway
   id>` (that one name, `DeleteDashboards` as the console identity; the IAM table below already
   lists `cloudwatch:DeleteDashboards` on `dashboard/PolicyBuilder-*`, and the steward's own role
   needs nothing). A dashboard that is already gone is not an error. If the delete fails, the
   Remove still counts as done: the failure is recorded on the change's result and shown on the
   card, and the dashboard can be deleted by hand.

A partial removal, a failed or stopped apply, and every other kind of change leave the folders,
the conversations and the dashboard alone. The outcome is recorded on the Remove card's result
(`gateway_reset`: the archived folder names, how many conversations were marked, and the
dashboard's `{name, deleted, error?}`). Nothing in
the plugin folder, and no plugin file, is touched.

## Preview limits

AWS Greenlight for Agents is a preview: it answers only in its preview Regions and only
for allowlisted accounts. Launchpad says so **before** a call fails:

- **Region**: no AWS call. The workspace's Region must be in `regions` (default
  `us-east-1`; plugin 0.2.2 itself knows more launch Regions, so widen the list only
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
needs, for the chosen scope (with [isolation](#running-the-plugin-isolated) the plugin's
calls are made by the plugin role instead, and the console identity needs
`sts:AssumeRole` on it besides the scope reads, the dashboard delete and the Memory
rows):

| Purpose | Actions | Resource |
|---|---|---|
| Greenlight service | `greenlight:AnalyzePolicies`, `greenlight:CheckAction`, `greenlight:SimulatePolicies` | `*` (no resource type in the Service Authorization Reference) |
| Dashboard | `cloudwatch:PutDashboard`, `cloudwatch:GetDashboard`, `cloudwatch:DeleteDashboards` | `arn:aws:cloudwatch::<account>:dashboard/PolicyBuilder-*` |
| Policies on the engine | `bedrock-agentcore:CreatePolicy`, `UpdatePolicy`, `DeletePolicy`, `GetPolicy`, `ListPolicies` | the engine and `policy-engine/<id>/policy/*` |
| Gateway | `bedrock-agentcore:GetGateway`, `UpdateGateway`, `InvokeGateway`, `ManageResourceScopedPolicy`, `ListGatewayTargets`, `GetGatewayTarget` | the gateway |
| Switch to enforce | `iam:PassRole` on the gateway's execution role, with `iam:PassedToService = bedrock-agentcore.amazonaws.com` | the gateway role |
| Results | `s3:PutObject`, `s3:GetObject`, `s3:GetObjectVersion` on `<bucket>/<prefix>simulations/*`, `s3:ListBucket` on the bucket | the results location |
| Gateway decisions without trace delivery | `logs:FilterLogEvents` on the gateway's APPLICATION_LOGS group, and the delivery reads listed under Onboarding reads, to find it (Gateway governance → the gateway → Decisions; read-only) | the gateway's log group |
| Onboarding reads | `logs:DescribeDeliveries`, `logs:DescribeDeliverySources`, `logs:GetDeliveryDestination`, `logs:FilterLogEvents` on the gateway's log group, `iam:GetRole` / `GetRolePolicy` / `ListRolePolicies` / `ListAttachedRolePolicies` on the gateway role | as listed |

`ManageAdminPolicy` is needed only for a policy that is not scoped to the gateway, which
Launchpad's checks do not produce. `access-analyzer:CheckNoNewAccess` belongs to access
analysis, which Launchpad refuses.

- **Cross-account (spoke) workspaces are not supported in this release.** The spoke
  role template (`infra/spoke/launchpad-workspace-role.yaml`) grants no Greenlight
  actions, and its `launchpad:template-version` is unchanged, so no spoke shows
  `outdated` because of Greenlight. In a spoke workspace the page opens, but the first
  action that calls the Greenlight service, or writes the `PolicyBuilder-*` dashboard,
  is refused by IAM (`AccessDenied` in the plugin's answer and in the thread), and the
  preview check then reports the account as refused for that backend process. The
  credential helper's assumed-role path has not been run against a real spoke either.
  A later template revision adds an opt-in grant once that path is verified.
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
| status, gateway scope, the history and the all-changes list, open a conversation (read-only unless it is yours), turns, read a change, reject, delete your own conversation | `perm:project.use` |
| confirm a change on a **managed gateway** | `perm:project.use` for the route, then `infra` in the handler, like Gateway governance's own policy writes: `project.write` while the workspace holds one project, an administrator once it holds several (one project's writer never changes the gateway another project runs on) |
| confirm a change in the **refund lab** | `perm:project.use` for the route, then the lab project's `project.write` (the lab's gateway is bound to that project only) |

With `admin_only: true` every route above except the status needs an administrator (403
`greenlight_steward.admin_only`); the status answers a member only `{enabled,
restricted}`, the page says it is for administrators, Gateway governance offers no
Greenlight button, and the menus and ⌘K do not list Greenlight for that member.
(`members_read` changes only this: see [Members read only](#members-read-only).) The
rest of the console treats the steward preset the same way: to a member (and to a
member's `/v1` API key) the preset agent and every session of a steward conversation
read as missing, so it cannot be run or continued from Chat or the API, its traces and
transcripts do not appear in Observability, and its registry record is not listed.

The evaluation routes that take a log group or a service name (the runtime-log data
source and its preview, log sessions, and evaluation runs over a log source) answer a
member who names the preset's as if it did not exist, and the pickers do not offer it.

What else quotes the preset's conversations reads as missing to a member too, whenever it
was made (also before `admin_only` was turned on):

- thumbs feedback on the preset's answers and the issues about them (`/api/issues/sync`
  run by a member opens none);
- evaluation runs of the preset or over its telemetry, with their results, findings,
  criteria and recommendations; runs that replay one of the datasets below; and the
  preset's online evaluation configs with their results and reports;
- datasets holding an item taken from the preset's sessions (the whole dataset, also
  when other items were added to it; its AWS copy too), and golden sets, labelling tasks
  and golden-set candidates made from them;
- calibration history (`/api/calibration/{criterion_key}`) recorded from such a task, with
  the sample text of its disagreements; its `status` is then that of the newest record the
  member may read;
- in a saved pipeline's last run, the ids of skipped or sent sessions that are hidden from
  the member (the counts stay as recorded).

Administrators see all of it.

**Log previews.** From any other log group, a member under `admin_only`, like a member of
an isolated workspace, gets the records of the runtime log group of an agent they can see,
and from elsewhere only records that carry a session they may see. Left out: sessions
hidden from them, model invocation logs that carry no session, and records without a
session in `aws/spans`, in a system preset's runtime group or in a group that is no
visible agent's. For an application's own log group the format rule can name the field
that holds the session. The preview and a pipeline run say how many records were left out
(`withheld`); with a keyword set the number is not given (the page only says that records
may have been left out), because it would tell whether a record the member may not read
holds that keyword.

What a member can still see:

- what an administrator copied by hand (a dataset item typed or pasted from the preset);
- an item this console cannot trace back: a prompt-only (`legacy`) dataset filled from
  the preset before this release, or one filled from `aws/spans` or a generated scenario
  of a conversation deleted before it;
- a calibration record that cannot be traced to the preset: its labelling task names no
  preset agent, run of the preset or session the console still knows (samples supplied by
  hand, or from a steward conversation since deleted). A member reads it, sample text
  included. A decided task itself cannot be deleted;
- the session id of a steward conversation deleted after a saved pipeline run that names it;
- the AWS copy of a dataset synced from the preset's sessions once its local dataset is
  deleted: deleting it here leaves the AWS dataset, which members then see as any other
  one made outside the console. Delete the AWS copy first;
- whatever AWS credentials of their own can read outside the console (CloudWatch Logs,
  AgentCore Memory).

**`admin_only` fails closed.** If the Greenlight setting does not validate (a typo, an
unknown key, an empty `isolation`, an `admin_only` that is not `true` or `false`, a
`members_read: true` without `admin_only: true`), the
plugin is off, and the preset and its sessions stay hidden from members unless the setting
says `admin_only: false`. Removing the whole setting ends the hiding, so uninstall the
preset first.

A conversation is **continued** and its changes are **confirmed** only by the member who
started it; anyone who can use the steward on that gateway can read it (see
[Conversation history](#conversation-history)). A change runs once, within 30 minutes, for
its owner, with its code, which no one else is sent. A newer request supersedes an open one.

### Members read only

`members_read: true`, together with `admin_only: true`, lets members **read** the
Greenlight page of the projects they belong to (`perm:project.use`, as before). It is one
setting for the whole console, off by default; there is no switch per conversation. To
turn it on, add the key and restart the backend:

```
LAUNCHPAD_GREENLIGHT_STEWARD='{"plugin_dir":"<plugin>/skills/agent-policies","admin_only":true,"members_read":true}'
```

**What a member sees.** Every conversation of the project, on every gateway, the
existing ones too: the list of them all, each gateway's history list, the whole
transcript, each change with its command, input, plan, summary, status and result, and
**All changes on this gateway**. That includes whatever is written there: the AWS
account ID, gateway, policy engine and results bucket names, IAM role names in commands
and results, the usernames of the people who started or decided something, and
everything an administrator typed. Error text is shown as it was recorded, in results
and in the row a failed turn leaves: it can name roles, other server paths or why the
isolation refused a run. The result of a full Remove lists the names of the archived
project folders (account, Region, gateway and a hash of the owner). A project folder's
path on the server is not shown: a member reads `<project>` in its place, an
administrator the real path. **Read through the existing conversations before you turn
it on**, and delete the ones members should not read (only the person who started a
conversation can delete it, also when its gateway is not available any more: open it
from the project's list; its change cards stay and are readable under All changes).
Administrators see a note on the page that members can read it.

**What a member never gets.** A change's one-time code as such: the field that carries it
is not sent to them. A code that somebody typed into the chat is ordinary text there, and
the model may repeat it; it is masked (`••••••`) in the title, the transcript and the
changes wherever it stands as one piece. One that was split with spaces, hyphens or
markup is not recognised. Either way a member cannot use it: confirming is refused to
them. An administrator who loses the role while a turn is still streaming gets the
change card without its code.

**What a member cannot do.** Open a conversation, send a turn, confirm, reject or delete:
the backend answers each with 403 `greenlight_steward.admin_only`, also in a conversation
the member started (before `admin_only` was on, or as an administrator then). Such a
conversation reads `read_only_reason: view_only` like every other, and nobody else can
continue it or confirm its changes either: only the person who started a conversation can.
A waiting change reads "Not confirmed yet". A link to a conversation that was deleted or
belongs to another project says that it does not exist or cannot be viewed.

**Where they get in.** The Greenlight menu entry, which is in the everyday modules a
member's sidebar starts with and opens the list of the project's conversations on every
gateway ([above](#conversation-history)), and Gateway governance, where the button says **View
Greenlight**. The page is marked read-only.

**Who sees the menu entry.** An administrator always does, also while Greenlight is off.
Anyone else sees it (in the sidebar of either console, simplified or full, and in ⌘K) only
where they can open the page to use or read it: not while Greenlight is off or its setting
is invalid, not under `admin_only` without `members_read`, not in a project where they lack
`project.use` (the project role `viewer`), and not until the status has answered. It is
asked again when the page loads and when the workspace or project changes, so a member's
open console follows a changed setting after a reload. Menu settings can hide the entry
from everyone. This only filters the menu: the page still opens by its URL and says why it
has nothing to show, and the routes above check every request.

**It works while Greenlight does not.** What a member reads comes from the console's own
database. The page needs no AWS call and stays readable when the plugin is missing or
unreviewed, the isolation is not ready or the preview is unavailable; the status tells a
member none of that. An administrator's page still needs an installed, accepted plugin.

**Everywhere else nothing changes.** Chat, `/v1`, Observability, evaluation, datasets,
feedback, issues, calibration, the registry and log previews keep hiding the preset and
its sessions from members exactly as described above.

**Rolling back.** A Launchpad version without this key does not know it, so the whole
Greenlight setting is invalid there: the plugin is off for everyone, and the preset and
its sessions stay hidden from members. Remove `members_read` before you roll back.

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

With [isolation](#running-the-plugin-isolated) on, in one same-account workspace in
us-east-1 on Ubuntu 26.04 (aarch64, systemd 259), with the backend under
`NoNewPrivileges=yes` and `ProtectSystem=full` and a throwaway gateway and policy engine:

- A conversation from onboarding through Analyze, Simulate, Approve, Enforce, Switch to
  enforce (refunds over the limit denied at the gateway) and Remove, every plugin action
  in the sandbox with the plugin role. `UpdateGateway` needed no `CreateGateway`, and
  SimulatePolicies wrote its results through FAS under the session policy.
- From inside the sandbox: the ledger, `helper.json`, `~/.aws` and the settings file do
  not exist, `sudo` fails, listening fails, both metadata addresses and every host
  listener (through loopback, `127.0.0.53` included, and the host's addresses) cannot be
  reached, another run cannot be signalled, and calls on another gateway, bucket, log group
  or dashboard, `CreateGateway`, `iam:ListRoles` and `sts:AssumeRole` are refused; without
  a confirmation, so are the writes on the conversation's own gateway.
- Stopping the backend's service, killing the caller, stopping or killing the launcher's
  instance, the time limit and the output limit each leave no sandbox process; only after
  the launcher is killed does the project folder wait for the next run to take it back.
- A host reboot, a failed install followed by a good one, and uninstall.
- On Ubuntu 24.04 (systemd 255), with a stand-in for the plugin: install, `verify`, the
  attacks above on host listeners, listening, signals between runs (the second run waits
  for the first) and deep folder trees, and uninstall. On both releases the preflight
  refused a sandbox whose address filter was weakened.

Not yet checked:

- The reason code a preview refusal carries (Launchpad treats `access_denied` from a
  Greenlight-calling module as "not allowlisted"); the account used was allowlisted.
- A gateway role or results bucket outside `launchpad-*`.
- With `isolation`: a conversation with the real plugin on a systemd older than 259,
  x86_64, and a host with IPv6 routes (the IPv6 metadata address is filtered by the same
  rule, checked by unit test).
- Spoke workspaces end to end (the credential helper's assumed-role session); they are
  not supported in this release.
- Regions other than us-east-1, and credentials expiring during a long `apply`.
- The command checks of [Security boundary](#security-boundary-and-enabling-prerequisites)
  were written against plugin 0.2.2's option definitions and checked offline; the
  stricter checks have not yet run in a real account.

## Security boundary and enabling prerequisites

Any member with `perm:project.use` can ask the model to run a plugin action, and every
action runs as the console's AWS identity. What stands between that member and that
identity is Launchpad's own checking, so this section says what it does and what it
does not do yet.

### How a command is checked

`app/greenlight_steward/commands.py`, for plugin release 0.2.2:

- **An exact allowlist of actions** (`ACTIONS`): each `(module, action)` the steward's
  flow needs, and nothing else. Refused: the sample agent, Strands Box, access analysis,
  the IAM policy generator, `environment.prerequisites create-results-bucket`,
  `agentcore.deploy export` / `check-export` / `keep-engine-mode`, the dashboard update,
  the network audit, `scripts/tool` (the bare AWS CLI and dogwood), and the
  `services.analyze` / `services.verify` actions, which the skill's instructions do not
  use (Analyze and Verify run inside `project.checks run`). Any action a later release
  adds is refused until it is reviewed. In 0.2.2 the only actions that write to AWS are
  `agentcore.deploy apply` and `accept` (confirmed by the user, below) and
  `environment.prerequisites results-bucket`, which writes one probe object under the
  scope's own results prefix (its `--bucket` and `--key-prefix` are fixed).
- **Access analysis stays out.** Plugin 0.2.2 adds `access_analysis.endpoints
  acknowledge` and `stop-acknowledging`, which record the owner's answer about which
  network endpoints an agent may reach and make the network check list them as
  acknowledged. They are not on the allowlist, and `project.config save` refuses
  `endpointsAcknowledged` (the plugin refuses it there too).
- **Exact options per action.** An unknown option, a short option, a positional
  argument, an option given twice (unless it repeats by design), a value on an option
  that takes none and a bare `--` are refused. The plugin's parser accepts unique
  prefixes of its long options, so `--project` would reach `--project-dir`: every
  prefix is an unknown option here. `--refused-policies` (on `project.checks run` and
  `simulation.simulate run`) takes only `leave-out`: the user's choice to replay the
  rest of a set without the policies the Simulate service refused to replay.
- **Fixed values.** `--project-dir` is the conversation's project folder, `--profile`
  the private profile (added when an action takes it and the command left it out),
  `--region` and `--account` the scope's, `--input` only `-` (stdin, never a file),
  `--gateway` / `--gateway-arn` the scope's gateway (`project.asks runtime` may also
  name it by its name), `--log-group` one of the scope's log groups, `--source` /
  `--fetch` a path inside the project folder. `cloudwatch.events fetch` takes no
  `--source-id`, and evidence sources are not offered at all (below): no action reads
  the content of another log group or bucket. `project.sources survey` still lists
  their metadata (other gateways that share tools with this one, their log group names
  and whether they are active), as `agentcore.gateways list` lists the account's
  gateways; it takes no `locations` here. In stdin, an `s3://` `location`, a `bucket` /
  `resultsBucket` and a `logGroup` must be the scope's own.
- **Every other value, and every string in the stdin JSON.** An ARN in any value must
  be the scope's own, and control characters and text that is not valid Unicode are
  refused. Region names, 12-digit accounts and AgentCore-style resource ids are checked
  only in values that name a resource, Region or account: the resource options above,
  and stdin members whose key looks like one (`*region*`, `*account*`, `*Id` / `*_id`, `*Arn`,
  `*Owner`, `gateway*`, `engine*`, `logGroup`, `location`, `bucket`). Free text (rule
  text, titles, names, descriptions, requirement units, labels) can mention
  `us-west-2` or a tool called `refund-validation`. stdin must be JSON and is accepted
  only by a command with `--input -`; a heredoc in the command is refused with a hint
  to put its text in the `stdin` field.
- **Saved settings.** `project.config save` writes the target the plugin's later
  actions read the gateway from. Launchpad writes its gateway id, ARN, policy engine
  ARN, gateway role (in the plugin's `{"gatewayId", "arn"}` form) and the target's
  name (the gateway's own, which the plugin shows in plans and pages), plus the Region, account, profile and results
  location, whatever the model sent; it drops `sources`. Before every action and again
  before a confirmed change runs, the backend reads the project's
  `.greenlight/config.json` back and refuses to run when it names anything outside the
  scope or any evidence source.
- **No evidence sources.** The plugin can read evidence from other accounts, other
  gateways' log groups and S3 log archives ("sources"). Launchpad offers only the
  scope's own gateway: a saved source, or one the onboarding picked
  (`.greenlight/sources/chosen.json`, and its target log group if it is not one of the
  scope's), stops every action until `project.sources choose` is run again without it
  (`survey` and `choose` themselves still run).

### How a change is confirmed

- The card's kind (Approve, Enforce, Deploy as log only, Deploy per policy, Back to log
  only, Switch to enforce, Switch to log only, Rollback, Remove, Accept) is read from
  the project, for an apply from the deployment plan the plugin wrote (its kind, mode
  and whether it stops enforcing), not taken from the model. The card shows the exact
  command, its stdin, the plan's deployment id, mode and engine change (for example
  `engine LOG_ONLY → ENFORCE`) and the plan's changes (operation and name). A deployment
  given by an id prefix (`--deployment 0003`) is written out in full, as the plugin
  resolves it.
- **An apply must be the plan the user picked.** Planning again in another mode (Log
  only, then Enforce) leaves the earlier plan in the project, and a model that does not
  read the whole planning output can name the earlier one. `greenlight_request_change`
  therefore needs the `kind` the user chose for an apply, and refuses the request, with
  nothing shown to the user, when the plan is another kind than that (`plan_mismatch`),
  or when a newer plan of another kind, mode or stop-enforcing exists in the project
  (`plan_superseded`: ask for the newer one, or plan again). Finishing or undoing a
  stopped apply (`--resume`, `--undo`) is not a new pick. The refusal tells the model
  to plan again rather than rewrite `kind` to fit.
- The request records a digest of the project's plans and policy sets. A confirmation
  is refused (`409 greenlight_change.state_changed`) when they changed since, and when
  the plan now has another kind; the change then reads `stale` ("No longer valid"),
  never runs, and the next turn tells the model to plan it again.
- Each conversation owner has their own project folder per scope, so one member's
  actions never change another member's pending change.
- A run is limited to 15 minutes. At the limit the whole process tree is stopped and the
  change reads `unknown`: the user is told to read the gateway and its policies back
  before anything else. A change left `running` by a backend restart also reads
  `unknown`.
- **The plugin's run is closed after an apply that ran.** An apply belongs to a plugin
  run (`project.runs`), which stays open until `project.runs complete`; while one is
  open, the next Enforce or Remove (in any chat) is refused with `run_in_progress`. The
  steward learns that an apply ran only when the user writes again, so a conversation
  that ends at the card used to leave the run open. Now, when an apply exits 0 and no
  other change of the same owner and gateway waits for confirmation, Launchpad runs the
  plugin's own `project.runs complete`. It changes nothing on the gateway, the plugin
  refuses it for a run that changes a policy set (Approve is the user's step, so an
  approve is never closed this way) and for an apply that stopped partway, and a run
  whose last deploy failed ends `failed`. The outcome is stored on the change
  (`result.run`), shown on the card, and told to the model. A failed or stopped apply
  keeps its run open for a retry; the card says to ask the steward to close it. The
  `run_in_progress` answer the model gets carries a note on how to close an older open
  run (`project.runs complete`, or `project.runs abandon`). Nothing here runs a gated
  change, and no confirmation is skipped.
- The conversation's changes are listed newest first (`pending_changes` in
  `GET /api/greenlight-steward/conversations/{id}`, and both consoles), with a card that
  still waits, runs or has an unknown outcome kept on top.

### The plugin process

Without [isolation](#running-the-plugin-isolated) (with it, see that section):

- Its environment is built from nothing: no AWS credential variables, no `LAUNCHPAD_*`
  settings, and `AWS_PROFILE` set to the private profile. It also sets
  `AWS_EC2_METADATA_DISABLED=true`, which only stops the AWS SDKs from asking the
  instance metadata service; it is not a security boundary, because the process can
  still connect to `169.254.169.254` itself (condition 3 below).
- The private AWS config and the credential helper's settings (the ledger's database
  URL among them) are 0600 files outside every project folder, and the config's
  `credential_process` names only the settings file, so the URL is no longer in the
  plugin's environment or on a command line an action prints. That is only half of
  keeping it from the plugin: the plugin runs as the same system user as the backend,
  so 0700 / 0600 do not stop it from reading `helper.json` (and the URL in it), and
  because `AWS_CONFIG_FILE` points at the private config, it can run the
  `credential_process` itself and get the credentials in clear text (condition 1
  below).
- Output is read in a bounded buffer (4 MiB) and credential-shaped strings (access key
  ids, secret keys, session tokens, private key blocks) are masked before anything
  reaches the model or the ledger.
- The plugin release is pinned: `VERSION` 0.2.2 and the SHA-256 of its `scripts/` tree.

### Left for later (and what each needs)

These were found in review. The checks above reduce each of them. The first four are
closed for an installation with [isolation](#running-the-plugin-isolated) on; "Today"
describes one without it.

| Item | Today | Risk | What to do |
|---|---|---|---|
| Operating-system isolation of the plugin (**closed by `isolation`**) | The plugin runs as the backend's own system user, with that user's home | A plugin action that reads a file by a path the checks do not know (a new release, or an option the allowlist missed) can read anything that user can read: the ledger, `helper.json` (with the database URL), and, by running the private `credential_process` itself, the console's credentials in clear text | Run the plugin as its own system user (or in a sandbox such as bubblewrap or `systemd-run`) that can read only the plugin folder and write only the conversation's project folder, with `HOME` set to that folder |
| Network access to instance metadata (**closed by `isolation`**) | `AWS_EC2_METADATA_DISABLED=true` only stops the SDKs from asking | A plugin process connects to `169.254.169.254` and takes the instance role's credentials | A per-user `iptables` owner rule for the plugin's own user, or a sandbox with no route to it (condition 3 below) |
| Long-term keys (**closed by `isolation`**) | On an IAM user's access keys the helper's output has no `Expiration` | The plugin holds keys that never expire | Refuse to enable, or exchange them for STS temporary credentials first (condition 4 below) |
| Session policy on the plugin's credentials (**closed by `isolation`**) | The helper returns the console's own credentials | A check the gate misses reaches everything the console identity can reach | Have the helper return credentials from `AssumeRole` with a session policy limited to the scope's gateway, engine, `PolicyBuilder-<id>` dashboard, results prefix and gateway-role `PassRole`. Once botocore can take a narrowed Greenlight role directly (a profile with `role_arn` and `credential_source`), the credential helper and its CodeQL `py/clear-text-logging-sensitive-data` dismissal can be removed |
| The Cedar text on the card | The card shows the plan's operations and names, and the model is told to show the Cedar text before Approve | The user approves what the model showed, which may differ from what the plugin saved | Render the policy text from the plugin's saved policy set on the card, in the backend |
| Cancelling an abandoned turn | A turn keeps running after its browser disconnects | A second turn on the same session can run alongside it | Give the turn a cancel flag checked between hand-offs, and refresh its claim while it runs |
| The credential helper's settings (not used with `isolation`) | The helper reads `config/launchpad.yaml` and the variables Launchpad passes it | A console configured only through other `LAUNCHPAD_*` variables can resolve another workspace and refuse to sign (fail-closed, hard to diagnose) | Pass the helper the resolved workspace context instead of letting it rebuild one |
| `alignment.digest sizes --read` | The gate takes one value per `--read` (the plugin's option takes several in one) | Repeating `--read` keeps only the last one, so one source is sized at a time | Allow several values after one `--read` |
| The reserved name | `greenlight-steward` is reserved only while Greenlight is on | An agent created with that name blocks a later install | Reserve the name always |

### Before you enable it outside a workshop

Turn Greenlight on in an account other than a workshop's single-purpose account only
when all of these hold. [`isolation`](#running-the-plugin-isolated) meets 1-3, and 4 for
the plugin (it only ever receives temporary role credentials); 5-7 are yours to check.

1. **The plugin runs as its own system user (or in a sandbox) that cannot read
   `helper.json` or the database.** Today the plugin and the backend are one user, so
   the 0700 / 0600 modes do not keep it out: the plugin's environment carries
   `AWS_CONFIG_FILE`, the private `aws-config` names `helper.json` in its
   `credential_process`, so the plugin can run that helper itself and get the
   credentials in clear text, and it can read `helper.json`, where
   `runner.helper_settings` writes `LAUNCHPAD_DATABASE_URL`. Moving the URL off the
   environment and the command line was only half of keeping it from the plugin.
2. **The credentials the plugin gets are narrowed.** Today they are the console's full
   identity (the hub's instance role, or the spoke role it assumes:
   `aws_clients.credential_process_output`). Use `AssumeRole` with a session policy, or a
   separate Greenlight role, limited to the chosen gateway, its policy engine, the
   results bucket and the gateway's log group, so that a hole in the command gate
   reaches only those resources (the second row of the table above). Narrowing the
   console identity itself to what Greenlight may change also meets this.
3. **The plugin process cannot reach the instance metadata service at the network
   level.** `AWS_EC2_METADATA_DISABLED=true` only stops the SDKs from asking; a child
   process can still connect to `169.254.169.254` and fetch the instance role's
   credentials. Block it for the plugin with its own user and a per-user `iptables`
   (owner match) rule, or with a sandbox that has no route to it. Do not treat the
   variable as a boundary.
4. **No long-term keys.** When Launchpad runs on an IAM user's long-term access keys,
   the `credential_process` output has no `Expiration`, so the plugin gets keys that
   never expire. In that case do not enable Greenlight, or exchange them for STS
   temporary credentials before they reach the plugin.
5. The workspace is a same-account workspace (spoke workspaces are not supported).
6. The installed plugin is release 0.2.2 (`plugin.verified` true) and
   `allow_unverified_plugin` is off.
7. Only members you would let change the gateway's policies can use the steward: either
   `admin_only` is on, or only they hold `perm:project.use` in the projects that can open
   the gateway (they can run every non-confirmed action).

**The workshop does not wait for conditions 1-4.** Each learner works in a temporary
account that is reclaimed when the event ends, and the identity is that account's
instance role; the command gate, the pinned plugin release and the masking of
credentials in the plugin's output are in place. Conditions 1-4 are for any other
account. A workshop sets neither `isolation` nor `admin_only`.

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
