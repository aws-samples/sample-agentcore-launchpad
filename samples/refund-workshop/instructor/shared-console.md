# Running the refund lab on a shared production console

The README's instructor setup runs the lab on a dedicated Dev console:
`serve.py` starts a private backend on loopback port 8011 whose default
workspace uses the lab's `<prefix>-data` bucket as its artifacts bucket. This
page covers the other supported shape. The lab can run inside an existing
Launchpad console that other labs share. That console runs with
`LAUNCHPAD_RUN_MODE=prod` and its normal login, and it keeps its CDK artifacts
bucket. Nothing here relaxes the console's login, cookies or permissions.

## What the backend requires on a prod console

The lab stays closed unless all of these hold:

- `LAUNCHPAD_REFUND_WORKSHOP` holds a complete binding, including
  `department_id`. A Dev binding without `department_id` does not open the lab
  on a prod console.
- The console login is on (`LAUNCHPAD_AUTH_PASSWORD` set). A prod console
  started with `LAUNCHPAD_ALLOW_OPEN_CONSOLE=true` and no password never serves
  the lab.
- `LAUNCHPAD_PER_AGENT_EXECUTION_ROLES` is `true` (the default).
- The binding's `region` is the lab Region, `us-east-1` or `us-west-2`.
- The process account and Region (`LAUNCHPAD_ACCOUNT_ID`, `LAUNCHPAD_REGION`)
  and the `default` workspace's account and Region equal the binding's.
- The `default` workspace has tier `dev` (the default tier) and an
  `artifacts_bucket` in its resources.
- The business project `project_id` exists, is active, is in shared IAM mode
  (not isolated), belongs to the department `department_id` and is bound to the
  `default` workspace.

Learners sign in with their own console accounts. Add each one to the lab
project with a role that grants `project.use` and `agents.deploy` (the built-in
`developer` role does). `project.use` reads the lab card
(`GET /api/refund-workshop`). `agents.deploy` creates and redeploys the agent.
Members of other projects see the card as disabled, and the lab agent can only
be created in the named project.

## Buckets

- Agent packages go to the workspace artifacts bucket, as for every other
  agent: `s3://launchpad-artifacts-<ACCOUNT_ID>-<REGION>/agents/rw90-<SLOT>-agent/deployment_package.zip`.
  The lab project is shared mode, so no `projects/<id>/` prefix is added.
- The lab's data bucket stays `rw90-<SLOT>-data`, derived from `prefix`. The
  backend never writes it. At save and deploy (including a resumed job) it
  reads the bucket's tags and public access block with
  `ExpectedBucketOwner=<ACCOUNT_ID>`. The bucket must carry a non-empty
  `RefundLab` tag and block all four kinds of public access, the same check
  `lab.py` makes before it serves.
- The runtime receives `RW_CONTROL_BUCKET=rw90-<SLOT>-data` for the
  `check_private_sample` exercise. The agent's execution role grants no S3
  access at all, so that read stays denied.

Host IAM, in addition to what any per-agent-role `zip_runtime` deploy already
needs on this console:

| Action | Resource |
|---|---|
| `s3:GetBucketTagging`, `s3:GetBucketPublicAccessBlock` | `arn:aws:s3:::rw90-<SLOT>-data` |

The package upload and the Runtime's code read use the grants every agent on
the console already has on `arn:aws:s3:::launchpad-artifacts-<ACCOUNT_ID>-<REGION>/agents/*`.
The host needs no object access to the lab's data or evidence buckets.

## Settings and where each value comes from

`course.py prepare --apply` writes `<LAB_PRIVATE>/rw90-<SLOT>.bindings.json`.
Copy only its `refund_workshop` object and add `department_id`. Do not copy its
`run_mode` or `resources`: the shared console keeps `prod` and its own
artifacts bucket and KB role.

| Field | Source |
|---|---|
| `account_id` | `refund_workshop.account_id` (the `--account` value) |
| `region` | `refund_workshop.region` (the `--region` value) |
| `project_id` | `refund_workshop.project_id` (the `--project` value); create this project on the console |
| `prefix` | `refund_workshop.prefix` (`rw90-` plus the `--lab` slot) |
| `knowledge_base_id` | `refund_workshop.knowledge_base_id` |
| `connection_id` | `refund_workshop.connection_id` |
| `gateway_id` | `refund_workshop.gateway_id` (starts with `<prefix>-refund-`) |
| `engine_id` | `refund_workshop.engine_id` |
| `agent_role_boundary_arn` | Optional. `lab.py` does not write it; set it when the account requires a fixed boundary on the agent role (see [role-boundary.md](role-boundary.md), including the extra host IAM). Omit it or leave it `""` for no boundary. |
| `department_id` | Not in the file. The id of the console department that owns `project_id`. The Dev launcher uses the prefix as the department id; any department slug works. |

On the console, as an administrator: create the department and the business
project (shared mode) with those ids, bind the project to the `default`
workspace, and add the learners to it.

Example host setup for a systemd backend unit (UserData or an operator shell,
as root). Replace the placeholders; `<REGION>` is the lab Region (`us-east-1` or
`us-west-2`). To set a permissions boundary on the lab's execution role, add
`"agent_role_boundary_arn":"arn:aws:iam::<ACCOUNT_ID>:policy/<BOUNDARY_NAME>"` to
the same JSON object. The single quotes keep systemd from
stripping the JSON's double quotes.

```bash
install -m 0600 /dev/null /etc/launchpad-refund-workshop.env
cat > /etc/launchpad-refund-workshop.env <<'ENV'
LAUNCHPAD_REFUND_WORKSHOP='{"account_id":"<ACCOUNT_ID>","region":"<REGION>","project_id":"<PROJECT_ID>","department_id":"<DEPARTMENT_ID>","prefix":"rw90-<SLOT>","knowledge_base_id":"<KB_ID>","connection_id":"<CONNECTION_ID>","gateway_id":"rw90-<SLOT>-refund-<GATEWAY_SUFFIX>","engine_id":"<ENGINE_ID>"}'
ENV
mkdir -p /etc/systemd/system/launchpad-backend.service.d
printf '[Service]\nEnvironmentFile=-/etc/launchpad-refund-workshop.env\n' \
  > /etc/systemd/system/launchpad-backend.service.d/refund-workshop.conf
systemctl daemon-reload
systemctl restart launchpad-backend
```

The same binding can live in `config/launchpad.yaml` instead, as a
`refund_workshop:` mapping with the same keys. An environment variable
wins over the file. The unit must already carry `LAUNCHPAD_RUN_MODE=prod` and
`LAUNCHPAD_AUTH_PASSWORD` (or `auth_password` in the YAML file).

To close the lab, remove the file (or the mapping) and restart the backend.
This stops Launchpad's own calls only. Retire the lab Runtime and its role
separately, as the README's cleanup describes.

## Not covered by the backend

- `serve.py` also records the knowledge base as owned by the lab project
  before it serves. A shared console has no such step. The lab's own checks do
  not need that record, but the Knowledge Bases page then lists the KB under
  the workspace's default project.
- The instructor scripts (`course.py`, `serve.py`, `cleanup.py`) are unchanged
  and still target the Dev console shape.
