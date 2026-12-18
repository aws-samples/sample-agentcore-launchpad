# Refund workshop

Use this exercise to trace a simulated refund through a generated HTTP Strands
Harness agent, an Agent Context created by the learner and an IAM-authorized
Gateway. The store, orders and receipts are synthetic. No payment service is
involved. The lesson data and rule are in Chinese. Use a fresh copy of
`results.csv` for each attempt.

## Workshop 2.1 guides

The classroom guides for the 2.1 mainline edition are in Chinese. Start at
[START.zh.md](START.zh.md). It links to the
[learner handbook](guides/student-2.1-main.zh.html) and the
[instructor guide](guides/instructor-2.1-main.zh.html). Both are
self-contained HTML files without external scripts, fonts or images. GitHub
shows their source, so check out or download the files and open them in a
browser. The guides were revised after one end-to-end run in a fresh account
and say which parts that run did not cover. They print file and Git tree
hashes rather than a commit ID; START.zh.md shows how to check them in a
checkout. Their four AWS console capture boxes, AWS-01 to AWS-04, now hold redacted screenshots from one
instructor run of the console steps. They are numbered separately from the placeholders in the learner exercise below.

## Start from source

Use one clean checkout of Launchpad containing this directory and the refund
workshop feature. Keep the frontend, backend and sample at the same revision.
Leave `config/launchpad.yaml` absent. The workshop is off by default.
From the repository root, install the locked dependencies with the repository's
Node.js version and uv, then install Chromium for the local browser rehearsal.

```sh
(cd frontend && npm ci)
cd backend
uv sync --frozen
uv run playwright install chromium
```

Run the remaining commands from `backend/`. Use a clean shell without AWS
credentials or application overrides for the rehearsal. The Python scripts
use a temporary ledger, synthetic service responses and two loopback sites.
The browser stops at review. Ports 8031, 8032, 5211 and 5212 must be free.
Keep all outputs outside the checkout.

```sh
sample=../samples/refund-workshop
out=$(mktemp -d)
uv run --offline --frozen python "$sample/check_template.py"
uv run --offline --frozen pytest -q "$sample"
uv run --offline --frozen python "$sample/instructor/check_submission.py"
uv run --offline --frozen python "$sample/instructor/check_browser.py" "$out/rehearsal"
uv run --offline --frozen python "$sample/export_template.py" --recipe "$out/refund-recipe.json"
cmp "$out/refund-recipe.json" "$out/rehearsal/refund-recipe.json"
```

The reference `requirements.lock` describes the Python 3.13 ARM64 runtime
dependency set. Launchpad builds its deployment package from the selected
features. The offline checks validate the fixture, browser flow and service
request shapes. Cloud permissions, network reachability and policy enforcement
require a separate authorized sandbox exercise.

## Get the learner recipe

Distribute only the exported `refund-recipe.json`. The instructor can generate
it with the command above. A learner with the assigned project can also choose
**Agents → Create → Strands → Refund workshop → Use the lab setup → Export
safe template** in V2. Both routes use the same teaching inputs. A ZIP from
`export_template.py` without `--recipe` is for offline inspection only.

**Moving from 2.0 to 2.1** — Keep the old package intact. The 2.1 importer
checks the entire file against the current export and rejects 2.0 files,
edited JSON, `template.json` and archives. Get a fresh 2.1 export from this
checkout or its wizard. In the destination project choose **Import and
rebind**, select that file, then select the new Agent Context. Repeat the
instructor setup and owner approvals in each new environment. Do not copy
resource IDs, code, private manifests, policy decisions or previous results.

## Instructor setup

Use a dedicated, non-production account for one learner, in `us-east-1` or
`us-west-2`; the lab supports only these two Regions. Set `LAB_REGION` to the
Region of the event and print it on the learner's resource card. Every lab
resource is created and checked in that one Region.
Use an authorized non-instance profile and a private directory outside the
checkout with mode 0700. Set `LAB_ACCOUNT` to the expected account number,
`LAB_PROJECT` to a new business project slug, `LAB_SLOT` to a unique string
of 12 lowercase hexadecimal digits and `LAB_PRIVATE` to the directory path.
Preserve the same values, checkout and directory for recovery and cleanup.
The shell examples below use Bash.

```sh
scope=(--account "$LAB_ACCOUNT" --region "$LAB_REGION" --project "$LAB_PROJECT" \
       --lab "$LAB_SLOT" --private-dir "$LAB_PRIVATE")
uv run python "$sample/instructor/course.py" prepare "${scope[@]}"
uv run python "$sample/instructor/serve.py" "${scope[@]}"
```

Both commands above print local previews. Read the generated stack definitions
in `instructor/stacks.py` and review costs, permissions and regional quotas.
For an authorized live session set `AWS_PROFILE` outside the repository. Add
`--preflight` to the prepare command to read inventory. To create resources,
run the same command with `--apply --confirm` followed by the exact confirmation
string from its preview. This creates billable resources. The instructor
provisions private buckets, roles, a managed knowledge base with the two
initial documents, its data source, a connection, the mock Lambda, a dedicated
Gateway in LOG_ONLY mode, an engine and log delivery. The script stops short
of creating an Agent Context, writing policy rules or enabling enforcement.

Provide a local `LAUNCHPAD_AUTH_PASSWORD` securely outside files and rerun the
serve command with `--serve`. It binds the lab's private SQLite database and
starts the API on loopback port 8011. In a second terminal run
`LAUNCHPAD_API=http://127.0.0.1:8011 npm run dev -- --host 127.0.0.1 --port 5199 --strictPort`
from `frontend/`. Keep both ports private. Use the default Dev workspace and
the assigned shared-mode project. An isolated project's permissions boundary
does not support this Gateway. Per-agent execution roles remain mandatory.
This is the dedicated Dev console shape. The lab can also open on an existing
shared production console (`LAUNCHPAD_RUN_MODE=prod`, normal login) without
`serve.py` or the loopback ports; see
[instructor/shared-console.md](instructor/shared-console.md). That shape has
offline tests only and has not been run live.

Learners check every lab step themselves with read-only AWS CLI calls from a
terminal with AWS CLI v2 and their own credentials; the instructor does not
check or grade during the lab. Besides `bedrock-agentcore:InvokeGateway` on
their Gateway, the learner identity needs `GetAgentRuntime` on their Runtime,
`iam:GetRole`, `ListRolePolicies`, `GetRolePolicy` and
`ListAttachedRolePolicies` on its execution role, `GetGateway` and
`ListGatewayTargets` on their Gateway, `GetPolicyEngine`, `ListPolicies` and
`GetPolicy` on their engine, `logs:FilterLogEvents` on the lab's Gateway,
mock Lambda and Runtime log groups, `s3:GetObject` on `control/marker.txt` and
the evidence bucket's `ledger/*`, and `s3:ListBucket` limited to the
`control/`, `calls/` and `ledger/` prefixes. Whoever provides the learner
identities configures these before class, after `prepare --apply`. The
instructor guide has the scoped policy.

## Learner exercise

1. In the AWS Context console **create your own Agent Context** and select
   the connection your instructor assigned. Wait for ACTIVE. Confirm that
   `orders.md` and `policy.md` are indexed. Leave `supplement.md` out for now.
   [AWS-01 · Context creation placeholder] [AWS-02 · Connection placeholder]
2. In the V2 wizard select the business project, import the fresh recipe and
   confirm **Agent identity** before choosing the active direct Context. All
   callers share the agent's retrieval permissions. Review the network profile or PUBLIC
   placement, IAM inbound auth, V2 ARM64 consumption billing and tool list.
   A VPC needs routes to the model, AWS Context, S3 and the Gateway control and
   data planes. Resolve preflight errors before deploying.
3. Use the questions in `cases.json` in fresh chats. Check that the initial
   answer cites both files and the supplement is absent. Add `data/supplement.md`
   to the same knowledge base source, synchronize it and repeat in a new chat.
   Confirm read-only that the control object exists and holds only synthetic
   text, then use `check_private_sample` on the same Runtime. Hash the S3
   request ID it returns and compare it with the `[lab-iam]` `request_ref` in
   the Runtime's log.
4. Review `rule.zh.md` with the authorized policy owner. Generate rules for
   the assigned Gateway in AWS Greenlight for Agents. The owner must review
   the policy version and separately approve enforcement. Verify the Gateway,
   the engine, both effective rules and ENFORCE mode yourself, read-only,
   before testing.
   [AWS-03 · Policy review placeholder] [AWS-04 · Enforcement placeholder]
5. Run the three cases in order. A 50,000 fen request should create a receipt
   and one ledger entry. Repeating it should return the original receipt and
   add no entry. The 50,001 fen request needs an explicit Gateway denial with
   **no downstream call**. Calling the mock directly bypasses this rule.
   An error or a missing receipt alone cannot prove a denial. Stop on any
   unconfirmed result. After log delivery settles, correlate the session,
   decision, invocation and ledger yourself with read-only calls: the
   Gateway's application log events for the request ID, the mock Lambda's
   START and REPORT lines, and the `calls/` and `ledger/` objects.

`instructor/check_evidence.py` is an optional offline tool outside the
classroom. It checks the internal consistency of a sanitized record that
follows `instructor/expected-evidence.json`, a synthetic example. The
classroom does not use it and learners hand in no record. Keep logs, private
identifiers, receipts and completed scorecards out of source control.

## Signed MCP client

`refund_client.py` sends one case from `cases.json` straight to the dedicated
Gateway. The learner kit ships it next to `refund-recipe.json`, whose `cases`
it reads there. It needs Python 3.10 or later and `botocore`
(`python3 -m pip install botocore`, or run it with `uv run` from `backend/`,
whose locked environment already includes botocore). It signs with SigV4 for
the `bedrock-agentcore` service using the default AWS credential chain and
never prints, logs or stores credentials or the signature. Learners run it
with their own credentials in part three. The caller needs
`bedrock-agentcore:InvokeGateway` scoped to that Gateway's ARN. Set `REGION`
to the lab Region, `us-east-1` or `us-west-2`, and `GATEWAY_ID` to the
dedicated Gateway.

```sh
python3 refund_client.py --gateway-id "$GATEWAY_ID" --region "$REGION" --list-tools
python3 refund_client.py --gateway-id "$GATEWAY_ID" --region "$REGION" --case first
```

`--list-tools` sends only `initialize` and `tools/list` and never calls a tool.
`--case first`, `retry` or `above` opens one new MCP session with a new policy
session ID and sends exactly one `tools/call` to `shop___refund`. The client
does not retry or follow redirects. It prints `key=value` lines: UTC times,
endpoint host, tool, arguments, policy session ID with its 16-character
`session_ref`, MCP session ID, HTTP status, the Gateway's request ID with its
`request_ref`, the JSON-RPC result or error and `outcome`. The request ID is the
`request_id` of the Gateway's application log events, which also carry the
`trace_id`. Exit codes: 0 allowed, 3 denied by the Gateway (JSON-RPC `-32002`),
4 other error or not sent, 5 unknown. Whether a case may be sent again depends
on the `outcome` line, not the exit code. `outcome=NOT_SENT`: the request was
not sent; without permission to invoke the Gateway the 403 comes at
`initialize` and gives `NOT_SENT`. Fix the cause and run the case again.
`outcome=ERROR` with a 4xx `tools_call_http_status` and no
`jsonrpc_error_code`: the Gateway rejected the HTTP request without a JSON-RPC
answer and the tool did not run. Fix the cause and run it again. Any other
`ERROR` and every `UNKNOWN`: the call may have reached the tool. Check the
receipts read-only and never send the case again.
`test_refund_client.py` covers the client offline.

## Recovery and cleanup

The learner retires the lab agent, detaches the connection and removes their
Context. The owner must retire enforcement and remove the rules separately.
Keep the dedicated Gateway in LOG_ONLY mode. Stop the loopback services.
Avoid concurrent changes while cleanup runs.

```sh
uv run python "$sample/instructor/course.py" cleanup "${scope[@]}"
uv run python "$sample/instructor/course.py" cleanup "${scope[@]}" --preflight
```

Only the second command reads AWS. After verifying the inventory, append
`--apply --confirm` and the cleanup preview's confirmation string to the first
command to remove owned resources. If interrupted, repeat preflight with the
same manifest, wait for pending changes to settle, then resume. A missing
permission, unclear owner or new reference blocks deletion. Inspect the
dependency and resolve it with its owner before retrying. Inventory checks
cannot lock other AWS writers. Retained buckets, objects, logs and local
evidence require a separate retention and cost review.
