# Upgrade / 升级

How to move a running Launchpad console from an older version to a newer one: the
code, the backend and frontend dependencies, and the SQLite ledger
(`data/launchpad.db`). Read it once end to end before you start.

中文版: [upgrade.zh-CN.md](upgrade.zh-CN.md)

> The sample is not hardened for production use (see
> [setup.md](setup.md#hosted-deployment--托管部署)). The steps below keep the data you
> already have safe, but you are responsible for testing an upgrade on your own
> host before your users depend on it.

## What an upgrade changes

| Part | Where it lives | How it is upgraded |
|---|---|---|
| Code | the git checkout | `git merge --ff-only` to the new commit |
| Backend dependencies | `backend/uv.lock` → `backend/.venv` | `uv sync --frozen` |
| Skill Lab packages, if this host has Skill Lab | `backend/app/skill_lab/requirements-lock.txt` → `data/skill-lab-venvs/` | `skill_lab_env.py update`, see [below](#skill-lab-the-packages-on-the-host) |
| Frontend | `frontend/package-lock.json` → `node_modules`, built into `frontend/dist` | `npm ci && npm run build` |
| Ledger | `data/launchpad.db` (SQLite) | **migrates itself on the next backend start** — there is no separate migration command |
| Configuration | `config/launchpad.yaml`, the systemd unit environment, `/etc/launchpad-*.env` | untouched; `config/` and `data/` are ignored by git |

The ledger migration runs inside `init_db` (`backend/app/core/db.py`) every time the
backend starts. It creates the tables that are new (`create_all`), adds the new
columns and indexes (`_migrate`, idempotent `ALTER TABLE … ADD COLUMN`), seeds the
`default` workspace and the `default` project, files every existing row into the
`default` project once (guarded by the `migration.projects_v1` marker in
`platform_settings`) and then checks that the schema matches the models and that
every row has a workspace and every project-owned row a project. If a check fails,
the backend refuses to start and says why in the journal. Restarting it again does
nothing new: every step is idempotent.

AWS stays the source of truth: the ledger holds identifiers and derived progress.
An upgrade does not create, change or delete AWS resources.

## Choose a path

| Path | When |
|---|---|
| [One-command upgrade](#one-command-upgrade) | The recommended first upgrade: the manual steps below in one command, rolled back automatically if the new version does not come up. |
| [Manual upgrade](#manual-upgrade) | Always possible. **Required for the first upgrade** from a version that has no **Configure → System update** page (any version before the online update feature) — or use the one-command upgrade. |
| [Online update](#online-update-configure--system-update) | Once you run a version with the online update and have installed the root updater. An administrator prepares, schedules and (if needed) rolls back from the console. |

The steps below use the reference host of the workshop: an Ubuntu EC2 instance, the
checkout at `/home/ubuntu/agentcore_launchpad` owned by `ubuntu`, the systemd unit
`launchpad-backend` running `uv run uvicorn app.main:app` from `backend/`, and nginx
serving `frontend/dist`. Substitute your own path, owner and units. If your host
also runs a `launchpad-frontend` unit (`vite preview`, see
[setup.md](setup.md#hosted-deployment--托管部署)), restart it together with the
backend wherever this page restarts `launchpad-backend`.

## One-command upgrade

`backend/scripts/upgrade.sh` runs every step of the [manual upgrade](#manual-upgrade) below in order and stops at the first one that fails. It ships with the **new** version, so take it from the release branch rather than from the old checkout (older versions do not have it):

```bash
cd /home/ubuntu/agentcore_launchpad
git fetch origin
git show origin/main:backend/scripts/upgrade.sh > /tmp/lp-upgrade.sh
sudo bash /tmp/lp-upgrade.sh --repo "$PWD" --dry-run      # checks, backup and rehearsal only — changes nothing
sudo bash /tmp/lp-upgrade.sh --repo "$PWD"                # the upgrade
sudo bash /tmp/lp-upgrade.sh --repo "$PWD" --install-updater   # the same, then install the online updater
```

| Step | What it does | On failure |
|---|---|---|
| 1. Preflight | checkout owner, no local changes, fast-forward to the target, free disk (`--min-free-gb`, default 3), `uv` and `npm` found, the systemd units exist | stops, nothing changed |
| 2. In-flight work | the running version's `inflight.py`; exit `3` stops the run unless `--yes` | stops, nothing changed |
| 3. Ledger backup | the **target's** `ledger_backup.py`, online and verified, renamed `….bak-<stamp>-preupgrade-<old sha>` (out of the rotation), with `config/launchpad.yaml` and `data/sso-secret.key` copied next to it | stops, nothing changed |
| 4. Rehearsal | the target's `rehearse_projects_migration.py` migrates a copy of that backup in a temporary worktree | stops, nothing changed |
| 5. Update | `git merge --ff-only`, `uv sync --frozen`, `npm ci && npm run build` (the old build kept as `frontend/dist.prev`), then the [Skill Lab packages](#skill-lab-the-packages-on-the-host) | rolled back; only the Skill Lab packages stay as they were and the upgrade goes on |
| 6. Restart and verify | restarts the units (the ledger migrates on this start) and waits for `/api/auth/status` to report the target's `version.sha` (`--health-timeout`, default 180 s) | rolled back |

`--dry-run` ends after step 4. The automatic rollback restores the code and `frontend/dist` of the previous commit, runs `uv sync --frozen`, restarts and checks the console answers again. The ledger stays migrated (old versions start on it — see [Rollback](#rollback)); the step-3 backup is still there.

Exit codes: `0` upgraded (or already at the target); `1` stopped in steps 1–4, nothing changed; `2` the upgrade failed and was rolled back; `3` the rollback failed too — follow [Rollback](#rollback) by hand; `64` bad arguments. Each run's full log is `data/upgrade/upgrade-<UTC stamp>.log`. See `bash /tmp/lp-upgrade.sh --help` for the rest (`--target` for a commit or branch, `--services` for the units to restart, `--health-url`).

## Manual upgrade

Run every command **as the owner of the checkout** (`ubuntu` here), not as root:
`git`, `uv` and `npm` running as root leave root-owned files in `.git`, `.venv`,
`node_modules` and `dist` that the service and later upgrades cannot rewrite. Only
`systemctl` needs `sudo`. Over a non-interactive SSH session `uv` may not be on the
`PATH`; use its absolute path (`/home/ubuntu/.local/bin/uv`).

### 1. Pre-checks

```bash
cd /home/ubuntu/agentcore_launchpad
stat -c %U .                                   # the owner: run everything below as this user
git status --short                             # must print nothing: local edits block a fast-forward
git rev-parse HEAD | tee ~/launchpad-prev-sha  # the commit to roll back to — keep it
df -h .                                        # free disk (see below)
(cd backend && uv run python scripts/inflight.py); echo "inflight exit=$?"   # if your version has it
```

- **Disk.** The upgrade needs room for a ledger backup (the size of
  `data/launchpad.db`), new Python packages, `node_modules` and a new `dist`. Keep a
  few GB free; the online update refuses to prepare below
  `LAUNCHPAD_UPDATE_MIN_FREE_GB` (default 3).
- **Work in flight.** A restart interrupts background work: evaluation runs that have
  not started their batch, Skill Lab jobs, open architect-assistant turns, running
  data pipelines. Deployments and workspace bootstraps resume from their checkpoint.
  `scripts/inflight.py` reads the ledger read-only and lists each item with what the
  restart will do to it. Exit `0` (nothing) or `2` (only items that resume): go
  ahead. Exit `3`: something would fail or be cleared — wait and run it again, or
  restart knowingly and tell the owners what to re-submit. The table of outcomes is
  in [agent-runbook-prod.md](agent-runbook-prod.md#update-recipe-verified-sequence).
  The online update asks for the same acknowledgement (see below).
  `inflight.py` cannot see a sign-off, a rollback of a release or a first move to `live` that is
  under way, which can take minutes: only the backend knows (the online update lists them). Ask
  that nobody starts one. If one was interrupted, look at the live version and repeat the same
  action.
- **Toolchain.** `uv` ≥ 0.8 and Node.js ≥ 20, as in
  [setup.md](setup.md#prerequisites--前置条件). The backend requires Python ≥ 3.12;
  `uv` provides it. Check `git --version` too: below 2.37, imports of Skills from git are
  refused after the upgrade unless they go through a proxy.
- **Network.** The host must reach the git remote, PyPI and the npm registry. The
  frontend lockfile also pulls `xlsx` from `https://cdn.sheetjs.com`, so allow that
  host if outbound traffic is filtered.

### 2. Back up the ledger

```bash
(cd backend && uv run python scripts/ledger_backup.py); echo "backup exit=$?"   # stop unless 0
```

`ledger_backup.py` copies the live ledger with SQLite's online backup API, so it is
safe while the backend is serving (a plain `cp` of the live file is not). It writes
`data/launchpad.db.bak-<UTC YYYYmmdd-HHMMSS>`, runs `PRAGMA integrity_check` on the
copy and prints its path, size and the `agents` / `jobs` / `eval_runs` row counts.
Exit `0` = written and verified; `1` = no backup; `2` = the copy failed the integrity
check (kept as `….corrupt`) — do not continue until you understand why. Only its owner can
read the copy (mode 600, also of the configuration that `upgrade.sh` puts next to it). Copies
from earlier versions can be readable for every user of the host: run
`chmod 600 data/launchpad.db.bak-*` once.

- **A version that predates the script** can run the new version's copy with the
  system `python3` (with `--db` the script needs no virtual environment):

  ```bash
  git fetch origin
  git show origin/main:backend/scripts/ledger_backup.py | python3 - --db data/launchpad.db
  ```

- **Keep this backup out of the rotation.** The online updater prunes
  `launchpad.db.bak-<stamp>` files beyond the newest 10 (`--keep 10`); a name with a
  suffix is never pruned. Rename the pre-upgrade copy, for example
  `mv data/launchpad.db.bak-<stamp> data/launchpad.db.bak-<stamp>-preupgrade`, and
  keep it until the new version has run for a while.
- **Also copy what is not in the ledger:** `config/launchpad.yaml`, and
  `data/sso-secret.key` if it exists (the key that encrypts the single-sign-on
  client secrets stored in the ledger; versions with SSO create it on first use
  unless `LAUNCHPAD_SSO_SECRET_KEY` is set). A ledger restored without its key cannot
  decrypt those secrets.

### 3. Rehearse the migration on the backup

Run the new version's migration on a copy first. `rehearse_projects_migration.py` ships
with the new version, so check the new commit out into a scratch worktree beside the
running checkout — the running service is not touched:

```bash
git fetch origin
git merge-base --is-ancestor HEAD origin/main && echo "fast-forward: ok"
git log --oneline HEAD..origin/main | wc -l          # commits you are behind
git worktree add --detach /tmp/launchpad-rehearsal origin/main
cd /tmp/launchpad-rehearsal/backend
uv sync --frozen
uv run python scripts/rehearse_projects_migration.py \
  /home/ubuntu/agentcore_launchpad/data/launchpad.db.bak-<stamp>-preupgrade
cd /home/ubuntu/agentcore_launchpad
git worktree remove --force /tmp/launchpad-rehearsal
```

The ledger you pass is only read. The script copies it to a temporary directory, runs
`init_db` on the copy exactly as the backend does on start (with AWS clients refused)
and prints, per table, the rows, the rows without a project before and after, and the
orphans (derived rows whose parent row is gone, which take their workspace's default
project), then the time `init_db` took and the result:

```text
table                          kind         rows  null before  null after  orphans
api_keys                       strict          …            …           0        …
…
init_db took 0.53s
OK every row has a workspace, every strict row a project; no drift
```

Exit `0` = the real upgrade will succeed. Exit `1` = a check failed; the migrated copy
is kept and its path printed — do not upgrade, keep the output and open an issue.
`--out /tmp/rehearsal.db` keeps the migrated copy for inspection. On the workshop
hosts `init_db` took 0.53 s (us-west-2) and 0.62 s (us-east-1), so the first start of
the new version is not noticeably slower.

If the new version has no `rehearse_projects_migration.py` (it ships with projects),
skip this step; the backup from step 2 is still your safety net.

### 4. Update the code

```bash
cd /home/ubuntu/agentcore_launchpad
git fetch origin
git merge --ff-only origin/main
git log --oneline -1
```

`main` is the release branch, and the branch the online update follows by
default. A host that still tracks the old `console-v3` branch can switch with
the same command: every `console-v3` commit is an ancestor of `main`, so the
merge is a fast-forward. Track a different branch or a specific commit the same way
(`git merge --ff-only <sha>`). `--ff-only` refuses anything that is not a
fast-forward of your commit, such as local commits or a history rewrite; resolve
that before you go on rather than forcing it.

### 5. Backend dependencies

```bash
cd backend && uv sync --frozen && cd ..
```

`--frozen` installs exactly what `backend/uv.lock` pins and fails instead of
re-resolving. Between a7f550d and the projects version, for example, the lock gained
`authlib` and `python3-saml` (single sign-on), which bring `xmlsec` and `lxml`. The
lock carries prebuilt `xmlsec` wheels for Linux x86_64 and aarch64 with glibc 2.28 or
newer (Ubuntu 20.04+, Amazon Linux 2023), macOS and Windows. On an older Linux
(Amazon Linux 2 has glibc 2.26) `uv` builds `xmlsec` from source and needs the
system libraries first — on Debian / Ubuntu
`sudo apt-get install -y pkg-config libxml2-dev libxmlsec1-dev libxmlsec1-openssl`.

The `systemd` unit runs `uv run`, which would also sync on start; running
`uv sync --frozen` yourself surfaces a failure before the restart instead of after.

Then the [packages of Skill Lab](#skill-lab-the-packages-on-the-host). The command does
nothing on a host without Skill Lab, and when they have not changed:

```bash
(cd backend && uv run --frozen python scripts/skill_lab_env.py update)
```

### 6. Frontend

```bash
rm -rf frontend/dist.prev && cp -a frontend/dist frontend/dist.prev   # the old build, for a quick rollback
cd frontend && npm ci && npm run build && cd ..
```

`npm ci` installs exactly `package-lock.json`. nginx (or `vite preview`) serves
`frontend/dist`, so **the build is required** — without it the browser keeps the old
console against the new API. nginx needs no restart.

### 7. Restart — the ledger migrates itself

```bash
sudo systemctl restart launchpad-backend          # + launchpad-frontend if you run that unit
sudo journalctl -u launchpad-backend --since "2 min ago" -q
```

On this start `init_db` migrates the ledger as described in
[What an upgrade changes](#what-an-upgrade-changes). The first start of the projects
version creates the `default` project, binds it to every workspace, files every
existing agent, job, dataset and their derived rows into it, and adds every
non-administrator with a workspace grant as an `inherit` member of that workspace's
default project. With one project per workspace nothing visible changes for your
users. Details: [architecture.md](architecture.md#operating-projects).

### 8. Verify

```bash
curl -s http://127.0.0.1:8000/api/auth/status        # public; includes "version": {"sha": …}
git rev-parse HEAD                                   # must equal version.sha
systemctl is-active launchpad-backend
sudo journalctl -u launchpad-backend --since "5 min ago" -q | grep -icE "error|traceback"   # want 0
```

`version.sha` is the commit the running process loaded; if it still shows the old
commit, the restart did not take. Then log in as an administrator in the browser,
open a few pages (agents, evaluation, **Configure → Projects**) and check that your
agents and history are there. When everything looks right, remove the old build:
`rm -rf frontend/dist.prev`.

## Online update (Configure → System update)

Once the host runs a version with the online update, an administrator can do the
next upgrades from the console. Install the updater once, as root, from the
checkout:

```bash
sudo backend/scripts/install_updater.sh                 # defaults from this checkout
# the workshop host has no launchpad-frontend unit (nginx serves dist/):
sudo backend/scripts/install_updater.sh --user ubuntu --services "launchpad-backend"
systemctl status launchpad-updater.path                 # expect active (waiting)
```

It copies `backend/scripts/apply_update.sh` to `/usr/local/lib/launchpad/` (an update
never replaces the script that applies it), writes `/etc/launchpad-updater.env` and
the units `launchpad-updater.path` / `launchpad-updater.service`. Re-run it only when
you deliberately want a newer `apply_update.sh`. An updater installed before the
[Skill Lab packages](#skill-lab-the-packages-on-the-host) had a lock file does not update
them: run the installer again once, or that command after each update.

On the page:

1. **Check** compares the running commit with the newest commit of
   `LAUNCHPAD_UPDATE_BRANCH` (default `main`) in `LAUNCHPAD_UPDATE_REPO`
   (default `https://github.com/aws-samples/sample-agentcore-launchpad`). Only a
   fast-forward is accepted: a host on a commit that is not an ancestor of that
   branch cannot update online — upgrade it manually once onto the branch.
   The default moved from `console-v3` to `main` once `console-v3` merged into
   `main`. A host whose environment sets `LAUNCHPAD_UPDATE_BRANCH=console-v3`
   explicitly keeps following that branch; remove the line (or set `main`) and
   restart the backend to switch.
2. **Prepare** builds the new commit in `data/updates/stage-<sha>` (`uv sync --frozen`,
   `npm ci`, `npm run build`, an import check and a start check on a temporary port
   with a throwaway ledger). The running console is not affected.
3. **Schedule restart** (in one minute, or at a time within 7 days) publishes an
   announcement. **If the restart would interrupt tasks in progress, the page lists
   them and you must acknowledge them before it schedules** (the API answers
   `update.inflight_unacknowledged` otherwise). At the time, the updater backs up
   the ledger (`ledger_backup.py --keep 10`), fast-forwards the checkout, swaps the
   built `dist` in, runs `uv sync --frozen`, updates the Skill Lab packages, restarts the units and waits up to 120 s
   for `/api/auth/status` to report the new `version.sha`. If that fails, it resets to
   the previous commit, restores the old `dist`, restarts and reports `rolled_back`.
4. **Roll back** prepares the commit the last update replaced; schedule it like an
   update.

Without the updater the page still checks and prepares, then shows the commands to
apply the prepared stage by hand. The full description is in
[setup.md](setup.md#hosted-deployment--托管部署), step 4 of *Hosted deployment*.

## Rollback

Roll back the code when the new version does not start or misbehaves:

```bash
cd /home/ubuntu/agentcore_launchpad
git reset --hard "$(cat ~/launchpad-prev-sha)"
cd backend && uv sync --frozen && cd ..
test ! -f backend/scripts/skill_lab_env.py || (cd backend && uv run --frozen python scripts/skill_lab_env.py update)
rm -rf frontend/dist && mv frontend/dist.prev frontend/dist      # or: cd frontend && npm ci && npm run build
sudo systemctl restart launchpad-backend
git rev-parse HEAD; systemctl is-active launchpad-backend
```

Versions older than the online update do not report `version.sha`; check the commit
with `git rev-parse HEAD` and the service with `systemctl` and the journal.

**Keep the migrated ledger if you can.** The migration only adds tables, columns and
indexes and fills new columns, and an older backend's startup check looks only for
columns its own models need, so an older version generally still starts on a migrated
ledger (checked for a7f550d: its `init_db` runs cleanly on a ledger the projects
version migrated). Data the new version wrote stays in the ledger; the older code
just does not show what it does not know (projects other than `default`, SSO
providers, network profiles). One exception: the projects version turns an agent's
inline VPC network (subnets + security groups, only used by agents with S3 Files /
EFS mounts) into a reference to a network profile. Older code cannot read that
reference, so such agents may fail to load there.

When you upgrade again after a rollback, rows the older version wrote without a
project are adopted on start into their workspace's project (a WARNING in the
journal) as long as each workspace has one project. In a workspace bound to several
projects the start refuses and names the tables; file the rows with
`backend/scripts/backfill_projects.py` (stop the backend first, see
[architecture.md](architecture.md#operating-projects)).

**Restore the backup only when you must** — the migrated ledger is damaged, or the
older version cannot work with it — and only if you accept losing everything written
since the backup (new agents, runs, users, audit rows). If a project was deleted for
good on the older version, a backup made after that does not help: it holds the same
`jobs` row with no workspace (see [Troubleshooting](#troubleshooting)), and the older
version does not start on it. Keep the ledger the new version repaired. With the service
stopped a plain copy is safe:

```bash
sudo systemctl stop launchpad-backend
mv data/launchpad.db data/launchpad.db.failed-upgrade
cp -a data/launchpad.db.bak-<stamp>-preupgrade data/launchpad.db
sudo systemctl start launchpad-backend
```

Restore `data/sso-secret.key` together with the ledger it belongs to, if you copied
one.

## Skill Lab: the packages on the host

Skill Lab runs its evaluation and training scripts on the backend host with an interpreter
and packages of their own, separate from `backend/.venv`. They used to be installed once by
`make bootstrap` and then stayed as they were, with the security fixes of that day. Now
`backend/app/skill_lab/requirements-lock.txt` names every package with its version and hash,
and `upgrade.sh`, the online update and `make bootstrap` install what it says. The console
runs without them, so a failure never stops an upgrade or a start of the backend. A host
without Skill Lab gets nothing installed.

**Is this host up to date?** Read-only, without AWS access; exit `0` = yes (or no Skill Lab
here), `1` = the packages that differ are listed:

```bash
(cd backend && uv run --frozen python scripts/skill_lab_env.py check)      # --json for a program
```

Exit `2` means that it cannot be read or used, for example because another user installed it.
An administrator sees the same list on the Skill Lab page while they differ.

**How an update works.** `skill_lab_env.py update` installs a new environment below
`data/skill-lab-venvs/` (about 110 MB), compares it with the lock file, opens a test file of
each kind with it and starts each script once. Only then `data/skill-lab-venvs/current`
points to it. New jobs use it; a job that is running keeps the one it started with. If a step
fails, the exit code is `2`, the new one is removed and the one from before stays in use. The
previous environment is kept, older ones are removed once no process uses them. Only
environments it made itself are removed, and nothing else in that directory.

- **Who runs it:** the owner of `data/`, which is the user the backend runs as. It refuses any
  other, also root: the backend may not be able to read what another user installs. If that has
  happened, Skill Lab goes on with the environment from before; run the command once as the
  right user and it installs a new one. The same holds for this step of `make bootstrap`.
- **How long it takes:** usually 10 to 60 seconds, for about 45 MB to download. It stops after
  5 minutes. During an upgrade the version from before keeps running until then. What is
  downloaded stays in uv's cache, so a second run can get further.
- **Where it is:** `data/skill-lab-venvs` must be a real directory. If it is a link, the
  command refuses. To have it on another disk, mount that disk there.

**Going back** to an older version of Launchpad: run the same command after the code is back;
it uses the kept environment again and downloads nothing. A version from before this one uses
`data/skill-lab-venv/`, which is never changed. Delete that directory when you no longer
intend to go back that far.

**An update script of your own** needs these two lines, run as the owner of `data/` and not as
root. A failure should not stop it:

```bash
# after `uv sync`, before the restart — and again after a rollback of the code
test ! -f backend/scripts/skill_lab_env.py || (cd backend && uv run --frozen python scripts/skill_lab_env.py update) \
  || echo "WARNING: Skill Lab packages not updated, the previous ones stay in use"
```

**The image of the Skill Lab worker** has packages too (Pillow 13.0.0 and pypdf 7.2.0 since
this version). No update script builds it: run `make bootstrap` while no Skill Lab job is
running, and re-bootstrap the other workspaces that have a worker. Until then the old image
keeps working.

## Skill Lab: narrow the worker role

Only for installations that already have a Skill Lab worker; a new one starts out narrow.
Until this is done, a Skill's code in a sandbox can read and change the files of every
Skill Lab job in the workspace, also another project's. The upgrade itself changes no AWS
permission. Repeat steps 2 and 3 for every workspace with a worker.

1. **Upgrade and restart the backend.** It works with the old and the new role and with
   the old and the new worker image. Do not go on while an older backend is still in use:
   with the new role it would lose every job.
2. **Redeploy the agents that may invoke every runtime of the account.** AgentCore puts a
   caller into the running sandbox whose session id it names. Roles written by this version
   leave out the Skill Lab worker and the coding runtime, but a role is written only when
   its agent is deployed. Three kinds of agents need it:

   - A2A agents;
   - agents with Delegation and no allow-list;
   - agents that still use the **shared execution role**, from before every agent got a role
     of its own. That role keeps its grant on every runtime, so such an agent has to move to
     its own role, whatever its settings are.

   The first two have the setting in their configuration. The third kind is listed, from
   `backend/`, by a script that changes nothing:

   ```bash
   uv run python scripts/migrate_agent_roles.py
   ```

   Redeploy each agent under `still on the shared role` from the console, or with
   `POST /api/agents/{id}/redeploy`, and run the script again: the list has to be empty.
   Look yourself at the agents under `could not read the live role`. A redeploy refuses
   Python requirements without a version; `scripts/migrate_pin_requirements.py --apply`
   adds the versions first. The script covers the `default` workspace only, and with
   `per_agent_execution_roles: false` there is no role to move to: turn that on first. See
   [setup.md](setup.md) for both scripts.
3. **Look**, from `backend/`. This writes nothing. It prints the state of the role, the
   policy it has now against the narrow one, the checklist below, and what stands in the
   way (jobs in progress, a worker image from before 2026-09-26):

   ```bash
   uv run python scripts/scope_skill_lab_worker.py --workspace default
   ```

4. **Go through the checklist.**
   - The backend runs this version, and no older one is in use. The script cannot see it.
   - The script runs from the backend's own checkout: it reads the jobs in progress from
     that ledger. Its path is printed.
   - Nobody submits a Skill Lab job until it is done, and it runs in `tmux` or `screen`.
   - A worker on platform version V1 is moved to V2, which takes several minutes and is
     not undone if the check fails.
   - The diff starts from the policy you expect. If it was edited by hand, the script saves
     it under `data/skill-lab/worker-role/` and puts exactly that back.
5. **Apply.** This changes AWS permissions; the credentials that run the bootstrap are
   enough.

   ```bash
   uv run python scripts/scope_skill_lab_worker.py --workspace default --apply
   ```

   A real worker session tries its own files and another session's, without calling a
   model, until its own are allowed and the other's refused three times in a row. If that
   does not happen within five minutes, or the script is stopped, it puts the previous
   policy back and fails.
6. **Run `--apply` once more after a few minutes.** It checks the role again.
7. **Run one small evaluation** for each CLI you use (`claude` and `codex`), and check
   that the worker's log group still receives log lines.

To check beforehand on real AWS what these steps rely on, without touching the worker, use
`scripts/check_skill_lab_sandbox.py`. Without an option it prints what it would create, what
it costs and what it deletes again.

**After an interruption** (the host went down, for example), look again: the script tells
from the role how far it got. `--apply` goes on from there and `--restore` goes back.

What the role loses: `s3:DeleteObject` and `s3:ListBucket`, all of `skill-lab/` outside
the session, all log groups but the worker's own, `logs:DescribeLogGroups` and
`logs:DescribeLogStreams`, X-Ray and CloudWatch metrics, and Bedrock Mantle. What it keeps:
any Bedrock model, and pulling images from the shared ECR repository. **That repository has
the images of all agents of the workspace, with the code of other projects in them**, and
their tags follow from the agents' names. To take that away too, give the worker a repository
of its own: [One image repository per project](#one-image-repository-per-project), step 5.

**Bootstrap never narrows an existing role.** `make bootstrap` rebuilds the worker image
after this upgrade because a vendored file changed; that is not needed for these steps.
**Jobs in progress** are interrupted by the restart as before; a training job can be
resumed and then uses the new layout. Finished jobs are on the backend host and do not
change; old transfer objects under `skill-lab/exec-jobs/` expire after seven days.

**Rollback.** Before going back to an older version, run the script with `--restore`;
otherwise every job fails there. If the older version is already running, run `--restore`
from a checkout of this one. That version's own bootstrap brings the jobs back too, but
leaves the role marked as narrowed; `--restore` corrects the mark.

## One image repository per project

Optional, and worth doing in a workspace that several projects share. AgentCore pulls an
agent's image with the agent's own role, and ECR has no permission per tag. While all images
are in `launchpad-agents`, the code of an agent that was built from an image can therefore pull
the images of every other project. After these steps it reaches only its own project's. The
upgrade itself changes nothing here. Repeat them for every workspace.

1. **Upgrade and restart the backend**, and let the first start finish. In a workspace of
   another account, update its role stack from `infra/spoke/` first. The console shows such a
   stack as outdated until then. That is a notice: it changes no permission, and nothing but
   these steps needs the update.
2. **Look**, from `backend/`. This writes nothing. It lists the agents that run an image, what
   each one needs, and what stands in the way:

   ```bash
   uv run python scripts/scope_agent_images.py --workspace default
   ```

3. **Switch over.** This creates one repository per project and sends new builds, releases and
   brought images there. Agents that run are not touched. Nobody should deploy meanwhile. It
   stops when the role that builds images cannot be updated, because every build would fail
   afterwards; if that role may push to `launchpad-agents/*` already, add
   `--build-role-checked`.

   ```bash
   uv run python scripts/scope_agent_images.py --workspace default --apply
   ```

4. **Deploy each listed agent again**, from the console; its owner can do it. An agent with a
   release gate has to be signed as well. Then take the shared repository from the roles, and
   repeat until nothing is listed. An agent whose last release can still be taken back to a
   version in the shared repository keeps it until the release after that:

   ```bash
   uv run python scripts/scope_agent_images.py --workspace default --narrow
   ```

   An agent listed as having no role of its own is moved with `scripts/migrate_agent_roles.py`
   first; until then it keeps the shared execution role, which reads the shared repository.
5. **Move the platform's own runtimes**, if the workspace has them. Both run code that is not
   the platform's. The image is copied, not built again, and the runtime is updated, which
   takes about 5 minutes: the script waits a minute until AWS has seen the change of the role,
   and tries again when it is refused for that reason. No job or turn may be running. In the role only the repository
   changes: whether the Skill Lab worker is
   [narrowed](#skill-lab-narrow-the-worker-role) stays as it is, and the two scripts can be
   run in any order.

   ```bash
   uv run python scripts/scope_agent_images.py --workspace default --platform skill-lab
   uv run python scripts/scope_agent_images.py --workspace default --platform coding
   ```

**Images from before** stay in `launchpad-agents`, and nothing deletes them. Once no agent is
listed any more, no version in use needs them, and an administrator can delete them. Not
earlier: AgentCore pulls an image again whenever it starts a version, also for a new endpoint
or a rollback. An agent that names one of these images goes on with the copy that was made
when it was deployed again. After they are deleted, these need another image, and answer
`byoc.image_not_available` until they get one:

- a rollback to an older snapshot of the settings that names an image nobody deployed since;
- after `--restore`, every agent that names a deleted image. Keep the images while you may
  still go back to an older version.

An agent that moves to another project after its image was deleted has to name the copy in the
repository of the project it left; it is copied from there.

**Costs.** ECR has no charge per repository, only for storage ($0.10 per GB-month in most
Regions). Layers are stored once per repository, so each project's base layers count again: for
a base of 0.5 GB, about $0.05 a month per project. The old images cost what they cost now until
they are deleted.

**A workspace that only receives releases** cannot copy an image inside its own registry. An
agent there that still names an image of `launchpad-agents` has to be released again.

**After an interruption or a failure**, run the same step again; it completes what is missing.
A step that failed says so and ends with exit code 1.

**Rollback.** Do this before going back to an older version, which builds into the shared
repository and writes the roles of ordinary projects for it only:

1. Run the script with `--restore`. It sends new builds back, lets the roles that pull from
   their project's repository and every boundary use the shared repository again, and moves the
   platform's runtimes back, about 5 minutes each. An agent that never had an image in either
   gets no new permission. If something failed, run it again until it says `done`.
2. It lists the agents that still run a version from their project's repository. Deploy them
   again **with this version**, and sign the release where there is a gate. This version keeps
   both repositories in the role while that goes on; the older one would not. Repeat until none
   is listed.
3. Now go back to the older version. No repository is deleted, and the inline policy
   `launchpad-agent-builder`, which `--apply` put on the role of the CodeBuild project, stays:
   CodeBuild may go on pushing to `launchpad-agents/*`. The CDK stack grants the same in a
   policy of its own. Where the role has that one, you can delete the inline policy.

## Several instances or Regions

Each deployment (for example one per Region) is an independent console with its own
checkout, ledger and workspaces; nothing is shared between them. Upgrade them one at
a time: back up, rehearse, upgrade and verify the first one, let it run, and only then
move to the next. A rehearsal per host is cheap (well under a second of `init_db` on
the workshop ledgers) and catches data that only that ledger holds.

## The Strands Studio canvas is retired

This version removes the Strands Studio canvas (方式C, method `studio`): the page
`/create/studio`, running and chatting with a flow before it is deployed, and AI Fix. An
agent cannot be created with it any more. **Agents built with it keep running, and the
upgrade does not change them or the ledger.**

| For an existing Studio agent | Before | Now |
|---|---|---|
| List, detail, chat, `/v1` API, evaluation, gated release, versions, observability, delete | works | unchanged |
| Redeploy without changing the code | from the canvas, which wrote the code anew | **Edit** → **Redeploy**: the stored code, with a role for exactly the models it calls |
| Redeploy, inbound auth, rollback, canary or promotion of a flow with an OpenAI or Mantle node | refused since 2026-08-03: its stored dependency has no version | works: the dependency takes the version the platform installs, also where an older version was stored |
| Inbound auth, rollback, canary or promotion of another flow | worked, but a node without a model could leave the role on a newer default than the code calls | works, with the models of the code |
| Redeploy, inbound auth, rollback or promotion when the code does not state a model | deployed; the calls could be refused | refused before the deploy, until you name the models |
| Any of these, or a canary, on an agent without stored code | deployed the platform's generic template | refused; the agent keeps running |
| Edit the code of a canary without the permission to deploy the agent | possible with `project.write` | refused (`403 canary.code_needs_deploy`): the canary starts with the stored code. Needs `agents.deploy`; the prompt can still be edited |
| A canary whose edited code adds a model | started; its calls were refused | refused; redeploy with that code instead |
| Change the network or a provider API key | on the canvas; for an OpenAI or Mantle flow refused since 2026-08-03 | **Edit** (`BEDROCK_API_KEY` only where one is stored). The old key is also removed from the stored flow |
| Generated code | view, copy, download | view, copy, download under **Edit**; the deployed package under **Code** |
| Read a provider API key in the agent's settings, a snapshot or an export | shown | `******`. An API client that sends a whole spec to `/redeploy` must fill in the real key |
| Change the flow, a prompt on a node or a model | on the canvas | not in the console. A canary or `POST /api/agents/{id}/redeploy` still takes edited `code` |
| Create a new one, also through `POST /api/agents` | works | `422 agent.studio_retired`. Use Strands (`zip_runtime`), your own code (`byoc`) or the managed Harness |

The one way a `studio` agent still appears where there was none: a promotion of an existing
one into a workspace that does not have it yet.

Before you upgrade: a flow that was drawn but never published exists only in the browser
that drew it. Publish it first if you want to keep its code. A flow with an OpenAI or Mantle
node cannot be published on the version before this one; copy its code from the canvas.

After you upgrade:

- **Settings left over are ignored.** The backend starts with any of them still in
  `config/launchpad.yaml` or the environment, and logs one warning with their names:
  `studio_exec_*`, `studio_local_exec_enabled`, `studio_ai_fix_enabled`,
  `execute_timeout_s`, `container_cli`, `codegen_*`, `studio_fallback_model_id`. Delete them
  when convenient.
- **Replaced a provider key?** Revoke the old one at the provider. Snapshots keep it, hidden,
  because a rollback to one of them publishes with it again.
- **`agent.stored_spec_invalid` on a redeploy** means another dependency was stored without a
  version, which only an API client could do. In `backend/`, run
  `uv run python scripts/migrate_pin_requirements.py --skip-registry` to list them and add
  `--apply` to pin them. It does not change snapshots.
- **Clean up the execution sandbox**, if you had set it up. Nothing uses it now, and the
  upgrade does not touch the host:

  ```bash
  rm -rf data/exec-venv data/exec-runs
  docker ps -aq --filter name=strands-exec- | xargs -r docker rm -f
  docker image rm launchpad-studio-exec:latest
  docker network rm launchpad-exec                       # setup_exec_docker.sh --harden-net
  sudo iptables -D DOCKER-USER -s 172.30.100.0/24 -d 169.254.169.254 -j REJECT
  # setup_exec_env.sh --hardened: nft, or iptables on a host without it; then the account
  sudo nft delete table inet launchpad_exec
  sudo iptables -D OUTPUT -m owner --uid-owner launchpad-exec -d 169.254.169.254 -j REJECT
  sudo ip6tables -D OUTPUT -m owner --uid-owner launchpad-exec -d fd00:ec2::254 -j REJECT
  sudo userdel launchpad-exec
  ```

  Skip the lines for what you did not set up, and use your own subnet and names if you
  changed them. If you installed a unit that re-adds the `iptables` rule at boot, disable
  it too. Check first that nothing else on the host uses Docker or that account.
- API clients of `/api/execute*`, `/api/conversations*`, `/api/fix-code/stream` and
  `/api/generate-code/status` now get `404`.

[Rolling back](#rollback) the code brings the canvas back. The ledger needs no change.

## Skills of agents are checked

An agent can only use Skills its project may use (see [architecture.md](architecture.md),
"A Skill in a spec is a name to look up"). Agents keep running, and those that use their own
project's, shared, workspace-level or preset Skills deploy and roll back as before: the first
start records which Skills each project's agents already use. Start a single backend process
for it: the new table is created then.

What an older version deployed does not change by itself: neither the package nor the role.
After the upgrade, list the agents to look at, from `backend/` with the backend's environment:

```bash
uv run python scripts/check_agent_skill_paths.py
```

It changes nothing, and prints workspace ids, agent ids and reasons only (`--help` explains
them). It reads the Registry and the agents' own roles; `--ledger-only` makes no AWS call.
Exit code 0 means nothing to look at. For each agent it lists: remove the Skill entry and
deploy the agent again, which writes a new package and role, or delete the agent. An agent
still on the shared execution role has no role of its own to check; see
`scripts/migrate_agent_roles.py`.

**Agents created between 2026-10-17 and 2026-10-22.** Versions from commit `9b4b39d6` up to,
but not including, `c2d481d8` showed the Skills of every project in the create page. In a
workspace with several projects, an agent created or edited with one of them may have a Skill
that another project registered. It keeps running. Its next deploy, rollback or canary is
refused with `409 agent.skill_other_project`, which names the Skill. The check above lists
such agents with the reason `other_project`. For each one, either remove the Skill, or get its
files from the other project, upload them in the agent's settings and deploy. Registered
Skills cannot be shared between projects yet. Agents that an administrator moved to another
project are not affected.

A Skill that was uploaded in the create page before the upgrade but not deployed yet has to be
uploaded again. The same is true for one uploaded while an older version was running again
after a rollback.

Knowledge bases: an existing data source is not changed. A new one can no longer point to one
of the platform's own buckets.

### Changing a Skill that agents use

Changing the files of a registered Skill now takes the permission to deploy every agent that uses it
([who may](architecture.md#who-may-change-the-files-of-a-skill)). Nothing stored changes.

| Who | Before | Now |
|---|---|---|
| `biz_owner`, `release_ops`, or a custom role with `project.write` but not `agents.deploy` | edit, re-import, delete, publish from Skill Lab | only Skills no agent uses |
| `developer`, `project_owner` | any Skill of the project | also needs `agents.deploy` in each other project whose agents use a shared Skill |
| Members in a `prod` workspace | any Skill of the project | only Skills no agent uses; an administrator for the others |
| Administrators | every Skill | unchanged |

An older version an agent can be rolled back to counts as use. To let somebody keep editing a Skill, grant
them `agents.deploy` in the project, or let them register a Skill of their own under another name.

## Long-term memory off means off

New agents start with long-term memory off, and off now means that no long-term record is
read or written for the agent. Upgrading changes no running agent: the new behaviour
starts with the agent's next publish. Records extracted earlier stay in the memory.

| Stored `memory` | From the next publish on |
|---|---|
| `long_term: true`, or no `memory.long_term` in an agent opened for editing in the console | Unchanged |
| `long_term: false`, Strands (HTTP, A2A) or Claude Agent SDK container | The conversation is stored and restored as before. Every event is written with `extractionMode=SKIP`, and no long-term record is read |
| `long_term: false`, Harness, no `memory_id` | Runs without AgentCore Memory (stored as `short_term: false`). It remembers a conversation while its Runtime session lives, by default until about 15 minutes idle and at most 8 hours, and then forgets the earlier messages without an error. The Memory page has no record; the Chat history is kept |
| `long_term: false`, Harness, `memory_id` of a memory without long-term strategies | Unchanged: the conversation is stored there |
| `long_term: false`, Harness, `memory_id` of a memory with long-term strategies | Create and publish answer `422 agent.memory_extracts_long_term`: set `"memory": {"long_term": true}`, or name a memory without strategies |

- **API callers.** An omitted `memory.long_term` is `false`. A `POST /api/agents` for a
  Harness that names a memory with strategies and omits the field used to succeed and now
  answers the `422` above.
- **Rollback of a Harness to an older snapshot** publishes it with the memory it had then;
  the deploy log says when long-term records are still extracted. The next ordinary publish
  applies the table. A Strands or Claude Agent SDK agent rolled back to `long_term: false`
  keeps its memory and writes with `SKIP`.
- **Agents converted from a Harness** follow the Harness rows, also in a canary. Their code
  uses the memory the agent names; before, it always used the workspace memory.
- **Promotion** to another workspace refuses a Harness with long-term memory off whose
  memory maps to one with strategies. A promotion rollback is not refused.
- **The execution role** keeps the grant on a memory while a version that uses it can still
  answer: the version being replaced, the one `live` serves, and the one a release rollback
  goes back to. The first publish after that removes the grant. A rollback further back gives
  the version it goes to its grant again before `live` moves.
- **System presets** (the architect, the Greenlight steward) are unchanged. The steward
  keeps its own memory.
- **Checked on AWS** (us-west-2, 2026-12-28): a Harness without memory still knew the
  conversation after 5 and after 9 minutes idle, and answered "unknown" without an error
  after 17. Events written with `SKIP` gave no record in any of the four namespaces in 17
  minutes; the same events without it gave records in all four.
- Launchpad does not set a Harness's idle time. AgentCore's default is 900 seconds
  (`idleRuntimeSessionTimeout`); a value set on the harness outside Launchpad is kept.

## Container images of agents are checked

An agent can only be deployed from an image its project may use (see
[architecture.md](architecture.md), "An image in a spec is a name to look up"). Agents keep
running, and nothing in AWS changes at the upgrade. Images your own agents built, images in
repositories of your own, and images a release copied deploy and roll back as before. The first
start records images that were pushed by hand to `launchpad-agents` and are in use. Start a
single backend process for it: a new table and a new column are created then.

What may need you:

- **An image of another project, or one nothing is known about, in `launchpad-agents`** is
  refused at the next deploy with `byoc.image_not_available`. Push your own images to a
  repository of your own.
- **A repository tagged `launchpad:project` for another project** is refused too. Repositories
  without the tag stay open to every project.
- **A Dockerfile that starts from a private ECR image** no longer builds
  (`byoc.private_base_image`). Use a public base image (`docker.io`, `public.ecr.aws`). If the
  base has to stay private, an administrator can build the image outside Launchpad, push it to
  a repository of your own, and the agent can bring it as an existing image. Agents that are
  already deployed are not affected.
- **An address with spaces around it, or with a tag and a digest,** is refused when the agent
  is saved.

After the upgrade, list the agents to look at, from `backend/` with the backend's environment:

```bash
uv run python scripts/check_agent_images.py
```

It changes nothing, and prints workspace ids, agent ids and reasons only (`--help` explains
them). Exit code 0 means nothing to look at. For each agent it lists: give it another image and
deploy it again, or delete it. `in_use_earlier` goes on working; look at who pushed the image.
`foreign_repository` is put right by deploying the agent again, and signing the release where
there is a gate.

**An agent that is moved to another project** keeps serving. If its image is in the repository
of the project it came from, or it uses a memory of that project, the next deploy gives its new
versions a role of their own, whose name ends in `-2`; the version from before keeps its role
and can still be started and rolled back to. Nothing has to be done. Both roles are deleted
with the agent. Moving an agent therefore hands over what its earlier versions can reach: the
new project can go back to such a version, which still reads the images and the memory of the
project it came from, and which an isolated project's permissions boundary does not limit.
Move an agent only to a project that may have that, and deploy it again soon.

**A rollback of a release is refused** when the role lacks what that version needs and cannot
be given it: `release.role_not_updated` (try again) or `release.version_of_another_project`
(roll back the settings instead). `live` stays where it is. In a workspace of another account
the role can only be read once its role stack is at template version 7 (`infra/spoke/`). Until
then a rollback over several releases goes ahead without giving anything back, and the backend
log says so.

In a workspace of another account, the `launchpad:project` tag of your own repositories is only
read once its role may do so; until then such a repository is open to every project, as before.

A backend that goes back to an older version ignores the new table and the new column. An agent
with a second role goes back to its first one with its next deploy; the second is left in IAM,
tagged `launchpad:agent-id`. An image a release copied
while the older version ran has to be released again after the next upgrade.

## Outside callers and agents that can run commands

**What changes.** People outside the console reach an agent through share links, Slack or
Feishu channels and the `/v1` API. From this version an agent that can run commands does
not answer them until an administrator allows it. Links, channels and API keys are kept;
they answer again once the agent is allowed or can no longer run commands. The console is
not affected. Nothing is deployed again by the upgrade.

**Paused after the upgrade:**

| Agent | Why | How it comes back |
|---|---|---|
| Claude Agent SDK, every one that exists | its template did not limit the agent's tools | publish it again |
| Managed Harness with Shell or file access | its own tools | remove them and publish, or allow it |
| Managed Harness last published before native tools could be chosen one by one | it has all of them | publish it with the tools chosen, or allow it |
| Bring your own code, canvas (Studio) agents, agents converted from a Harness, imported Runtimes and Harnesses | the platform cannot tell what the code does | allow it |
| Strands with a custom Python tool that runs in the runtime | the tool's code | run the tool in the Code Interpreter and publish, or allow it |
| Any with an environment variable that decides which programs are loaded: `PATH`, `HOME`, `PYTHONPATH`, `NODE_OPTIONS`, `LD_PRELOAD`, `AWS_CONFIG_FILE` and the like, and `CLAUDE_…` other than limits and `CLAUDE_CODE_DISABLE_…` | the platform cannot tell what is loaded | remove the variable and publish, or allow it |
| An agent whose agent tools or Delegation reach one of the above, also over other agents. Delegation without an allow-list counts every agent it can find | it hands the question on | allow it, or allow the agent it hands on to, or give Delegation an allow-list |

Everything else goes on answering: Strands agents with the built-in, sandboxed and Gateway
tools, and Harnesses without Shell and file access.

**What to do.**

1. Sign in as an administrator. The to-do list on Home names every agent whose outside
   access is paused, with the reason, and opens it. It lists agents that are *active* and
   have a link, a channel or an API key. System presets are not in it: the Solution
   Architect has Shell and is paused too, and is allowed on its own detail page.
2. Publish the Claude Agent SDK agents again (they carry a *Publish again* tag in the
   agent list). Read the next section first. Behind a release gate the version that
   answers changes only when the release is **signed**, so the agent stays paused until then.
3. For an agent that must go on running commands for outside callers, open *Outside
   access* on its detail page (V3: the access tab) and choose **Allow…**. The dialog says
   what that means. It can be taken back at any time, and both are in the audit log
   (`external_entry.allow`, `external_entry.revoke`).

**When a permission ends by itself.** It was given for what the agent could do then. It
ends, and the entries are paused again, when a published version can do more, runs other
code (bring your own code, a custom tool, a local MCP program) or hands questions to
another agent that can run commands. Changes of the prompt, the model or the knowledge
bases do not end it. An administrator who publishes can tick *Keep outside access allowed*
in the same step; nobody else can, and nothing is kept without the tick.

**What the version and the agents it reaches are taken from.** Behind a `live` endpoint it
is the version AWS confirmed. While a move there is under way, failed or timed out, and for
up to a minute after the upgrade, every version the endpoint may serve counts; the platform
asks AWS again every minute, and when the release page is opened. A confirmed version is read
again every hour. An agent that was removed
from the console goes on counting for the agents that call it as long as AWS may still run
it, which is always so for an imported one. Take it out of their settings and publish, or
check in AWS that its Runtime or Harness is deleted and allow them. An image you bring is
told apart by its digest: another image under the same tag ends the permission.

**Going back to the older version** takes these limits away: old links, channels and keys
of every agent answer again at once.

**Not covered.** Systems that call AgentCore with AWS credentials or a JWT directly do not
go through Launchpad. Their access is the IAM policy or the identity provider; review it
for the agents above.

### Claude Agent SDK agents: what publishing again changes

The current template gives an agent the tools you chose and no command line: subagents,
MCP servers, knowledge bases, Delegation, and with Skills the Skill and the files in it.

- A message is text as it was written. A file named with `@` in a message, in a subagent's
  task or in a Skill is not put into the conversation; the agent reads it with its file tool
  where it may. Messages that start with `/` are not commands, and a Skill is used by asking
  for it. No `CLAUDE.md` is loaded, also not from a mounted directory.
- The image has `claude-agent-sdk` 0.2.205, the version the tests run with, and no longer the
  newest 0.2.x.
- Scripts that come with a Skill are not run. Use a Harness with Shell selected, or Strands
  with the sandboxed tools.
- Of a Skill's header only the describing fields go into the image; `hooks` and
  `allowed-tools` do not. The deploy log lists what was left out.
- Directories you mounted (S3 Files, EFS, the session output folder) can be read and, when
  they are read-write, written with file tools. Links and files with more than one name
  are refused there. Managed session storage has no file tools.
- An MCP server that is started by a command can still read the agent's environment, so such
  an agent needs an administrator's permission for outside callers.

Other sessions and agents can write to shared storage too. What an agent reads there is
input like a web page, not an instruction you gave.

### New Harnesses start without Shell and file access

The create pages and the architect assistant select neither. Existing Harnesses keep what
they have, and a conversion to code takes over what the Harness had. An architect assistant
that is installed already goes on proposing both until its preset is updated (skill 1.5.9:
the System presets page shows the update).

## Feishu groups: only a mention is answered

**What changes.** In a Feishu or Lark group the agent answers only messages that mention
its bot, in a topic too. @everyone, a mention of another bot and a reply without a mention
get no answer. Before, a Feishu app that is allowed to read every group message
(`im:message.group_msg` or `im:message.group_msg.include_bot:read`) had every text in the
group answered; an app that only receives messages that mention it notices no difference.
Direct messages and Slack are as before; Slack channels always needed a mention.

**What to do.** Nothing: channels that are connected keep working. Launchpad asks Feishu
once who the app's bot is, for an existing channel the first time somebody mentions a bot in
a group. This uses the stored app ID and secret and needs no further permission. If it
fails, groups get no answer, and the share dialog in V2 chat says why: credentials that are
no longer valid (revoke and connect again), the bot feature of the app is off, or the server
cannot reach Feishu. Tell the people in such groups that they have to mention the bot now.

**Going back** to an older version brings the old behaviour back.

## New optional settings

All of these have defaults, so an upgrade needs none of them. Each is a key in
`config/launchpad.yaml` or the upper-cased name with a `LAUNCHPAD_` prefix in the
unit environment. Added since a7f550d (`backend/app/core/config.py`):

| Setting | Default | What it does |
|---|---|---|
| `update_repo` / `update_branch` | `https://github.com/aws-samples/sample-agentcore-launchpad` / `main` | Source of the online update. |
| `update_enabled` | unset | `false` turns the online update off; unset = scheduling only where the updater is installed. |
| `update_min_free_gb` / `update_stage_max_gb` | `3` / `6` | Free disk needed to prepare; size cap of a prepared stage. |
| `eval_cost_prices` | `{}` | Overrides of the evaluation unit prices used for cost estimates; keys you leave out keep their defaults. |
| `project_inference_profiles` | `false` | Per-project Bedrock application inference profiles for isolated projects (cost per project). |
| `assistant_digest_model_id` | `""` | Model of the architect assistant's digest of confirmed items; empty = the workspace's default model. |
| `assistant_context_window_tokens`, `assistant_replay_max_tokens`, `assistant_replay_max_turns` | `0`, `200000`, `12` | The architect assistant's replay budget. |
| `model_context_windows` | `{}` | Input context windows by model-id substring, for models without one in the price table. |
| `skill_lab_max_output_mb`, `skill_lab_max_output_files`, `skill_lab_max_reply_mb`, `skill_lab_min_free_disk_mb` | `512`, `20000`, `8`, `1024` | Limits on what a Skill Lab task may send back, and the free disk space jobs leave; see [setup.md](setup.md#skill-lab). |

Environment only: `LAUNCHPAD_SSO_SECRET_KEY` (a Fernet key for SSO client secrets;
without it a key file `data/sso-secret.key` is created) and
`LAUNCHPAD_PUBLIC_BASE_URL` (the browser URL, needed for single sign-on). Single
sign-on, cost tags, network profiles and storage are configured on their
**Configure** pages, not in settings; see [setup.md](setup.md) and
[sso-identity-center.md](sso-identity-center.md).

## Troubleshooting

| Symptom | What to do |
|---|---|
| `git merge --ff-only` refuses | Your checkout has local commits or edits (`git status`, `git log origin/main..HEAD`). Move them aside, or check out the release branch on a clean checkout; do not force-reset over work you need. |
| `uv sync --frozen` fails building `xmlsec` / `lxml` | No prebuilt wheel for your platform: install `pkg-config` and the `libxml2` / `libxmlsec1` development packages (step 5) and re-run. |
| `npm ci` fails | Check access to the npm registry and to `cdn.sheetjs.com` (the `xlsx` package), and the Node.js version (≥ 20). `npm ci` deletes `node_modules` first; a half-finished run is fixed by running it again. |
| The page looks unchanged after the restart | `npm run build` was skipped or failed — `frontend/dist` is still the old build. Build again; hard-reload the browser. |
| The service does not come up | `sudo journalctl -u launchpad-backend -n 200 --no-pager`. Look for the first `Traceback`. An `ImportError` / `ModuleNotFoundError` means the dependencies were not synced: run `uv sync --frozen` as the owner. A `Permission denied` under `.venv`, `node_modules` or `data/` means a step ran as root: `sudo chown -R ubuntu: <path>`. |
| `ledger schema is behind the models` | A column the code expects was not added by `_migrate`. Do not edit the ledger by hand: roll the code back (the ledger is still usable) and report the listed `ALTER TABLE` lines. |
| `ledger rows with no workspace_id` / `ledger rows with no project_id` | Rows that the startup checks cannot place. For `project_id` in a workspace with several projects, run `backend/scripts/backfill_projects.py --workspace <id> --project <id>` with the backend stopped. For `workspace_id`, rolling the code back does not help: the row is in the ledger and the older version refuses it too. `jobs=<n>` after a project was deleted for good is repaired by this version on its first start, so upgrade instead of rolling back. Anything else: keep the log line and report it; until a fixed version exists, only a ledger backup from before the row was written starts, without what was written since. |
| Any other migration error, or the rehearsal fails | Stop. Keep the journal or the rehearsal output, roll the code back, and restore the ledger backup only if the migrated ledger does not work with the old version. |
| An alert rule's detail ends with `webhook refused (…)` | The rule's webhook URL was saved before the platform checked it and does not pass: it is not https, carries a user name or password, or its host does not resolve or resolves to a non-public address. Nothing is sent there any more; the URL itself was not changed. Set a public https URL with `PATCH /api/alerts/{id}` (`webhook_url`), or delete the rule and create it again. A rule that is still firing then sends the notification it could not send. |
| Right after the upgrade a webhook arrives for a rule that has been firing for a while | Expected, once per rule. Before, a **Re-check now** that saw the breach first left the webhook unsent; the upgrade marks firing rules that were never notified, and the first background check sends them. A firing rule that was notified before is assumed to have been told and stays quiet until it fires again. |
| Re-importing a Skill says it came from a URL with a user name or password | They are no longer stored with a Skill imported from a URL. Records saved before the upgrade are not rewritten: the console shows their source as `https://***@…`, and the password stays in the Registry record until the Skill is re-imported once (which still works) or deleted. If others could read those records, change the password. Afterwards, update such a Skill with a `.zip` on its edit page. |
| A Skill can no longer be imported or re-imported from git | See [troubleshooting.md](troubleshooting.md#registry): a symbolic link in the Skill's directory, a private repository that relied on the server's git credential helper, or git older than 2.37. Skills already registered keep working. |
| The Skill Lab page says the packages on this host are not the expected versions, or the upgrade log says they were not updated | The installation of the new ones failed, often because PyPI or your mirror was not reachable, or the online updater is older than this step. Jobs run with the previous packages. Run `uv run python scripts/skill_lab_env.py update` in `backend/` as the owner of `data/`; it prints the reason. See [Skill Lab: the packages on the host](#skill-lab-the-packages-on-the-host). |
| A Skill Lab task fails with `the checks could not run in the sandbox` | The checks that open images and documents run in the judge's sandbox now (`skill_lab_judge_sandbox`). The message has the reason. The row does not count for the score. |
| A check of a PDF, `.doc`, `.xls` or `.ppt` file is not scored, with `the judge's sandbox cannot run …` | The sandbox has only the programs below `/usr`, and this host has the named one somewhere else, for example in `/opt`, in `/snap` or in a home directory. Install the package of the operating system: `poppler-utils` for PDF, `libreoffice` for older Office files. An administrator sees the same on the Skill Lab page. |
| A Skill Lab task scores 0 with `the sandbox output was refused`, or a task generation job fails with it | The task left a link, a hard link or a special file in its working directory, for example from `npm install`, a Python virtual environment or a local `git clone`. Only plain files and directories are accepted now. Links in the Skill's own directory (`.agents`) count too; tasks with those could pass before. Let the Skill or the task create them outside the working directory, or delete them before it finishes, and run the job again. |
| Resuming a Skill Lab training job is refused with `entries that are not plain files or directories` | Its `out/` directory has links, which can only come from before archives were checked, or from a tool that makes hard links, such as some backup tools. Nothing was deleted. Submit a new training job, and look into where the links come from before you delete the old one. `find data/skill-lab/jobs \( -type l -o -type f -links +1 \)` lists them for all jobs and should print nothing. |
| A Skill Lab task fails with `larger than … MB`, `more than … files and directories` or `not enough free disk space` | A limit that did not exist before; the message names it. If the output is wanted, raise the setting (see [setup.md](setup.md#skill-lab)); otherwise let the Skill delete what it does not need. For disk space, delete old jobs or enlarge the disk. |
| A Skill Lab task set can no longer be saved or run because of a task's `id` | The id names a directory and cannot be used as one, for example `.` or `claude_raw.txt`: rename the task. Other ids a task set already has keep working; only new ones are limited to letters, digits, `.`, `_` and `-`. |
| Every Skill Lab task fails after going back to an older version, with `produced no result.json` | The worker role is narrowed and the older backend does not use it that way. Run `scope_skill_lab_worker.py --restore`; see [Skill Lab: narrow the worker role](#skill-lab-narrow-the-worker-role). |
| A member sees `‹launchpad:hidden›` for environment variables, or only a short reason for a failed deploy; an API client that read a spec gets `agent.hidden_values` when it sends it back | These are for who may deploy the agent: `agents.deploy` in the project and, in a `prod` workspace, an administrator. Grant the permission, or let somebody who has it look. The stored values and the deployed agent are unchanged. |
| Saving an agent answers `agent.hidden_credentials`, or a tool's or an MCP record's URL shows `https://***@…` | The user name and password in such a URL are no longer shown; the deployed agent still uses them. Saving keeps them while the URL stays as it is or only its path or query changes; otherwise, for a new agent and for a canvas (Studio) agent, enter the complete URL. **Redeploy** agents with a REST tool: until then the running version writes the tool's complete URL into its runtime log when a call fails, and into the default description the model sees. Release bundles and project exports made after the upgrade do not contain them either. |
| Deploying or rolling back an agent answers `agent.skill_path_invalid`, `agent.skill_not_found` or `agent.skill_other_project` | A Skill entry is not one Skill of this workspace, or not one this project may use. The running version is not affected. Open the agent, remove the Skill, and pick it from the list or upload it again. See [Skills of agents are checked](#skills-of-agents-are-checked). |
| Editing, re-importing or deleting a Skill is greyed out or answers `registry.skill_in_use` | Agents use the Skill that you may not deploy. See [Changing a Skill that agents use](#changing-a-skill-that-agents-use). |
| Saving, deploying or rolling back a BYOC agent answers `byoc.image_not_available` or `byoc.image_invalid` | The image is not one this project may use, does not exist, or the address is not exactly one ECR image. The running version is not affected. See [Container images of agents are checked](#container-images-of-agents-are-checked). |
| A Dockerfile build fails with "the Dockerfile uses an image of a private ECR repository" | Private base images cannot be used in a build. Use a public one; see [Container images of agents are checked](#container-images-of-agents-are-checked). |
| `curl /api/auth/status` reports the old `version.sha` | The process was not restarted, or it runs from another checkout: check `WorkingDirectory` with `systemctl cat launchpad-backend`. |

## Reference: the 2026-10-16 upgrade

The workshop host in us-west-2 went from `a7f550d` to the projects version (`0c70391`,
252 commits) with exactly the manual sequence above: online backup to
`data/launchpad.db.bak-<UTC timestamp>-preprojects`, rehearsal on a copy
(`init_db` 0.53 s; 0.62 s for the us-east-1 ledger; "OK every row has a workspace,
every strict row a project; no drift"), `git fetch` + checkout, `uv sync --frozen`
(new: `python3-saml`, `xmlsec`, `lxml`), `npm ci && npm run build`,
`systemctl restart launchpad-backend`, and `/api/auth/status` reporting the new
commit as `version.sha`.
