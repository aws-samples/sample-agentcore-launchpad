# Troubleshooting / 故障排查

Real, verified gotchas from building and running the platform on AWS. Every
entry below was observed during implementation — none is speculative.

中文版: [troubleshooting.zh-CN.md](troubleshooting.zh-CN.md)

## Account & environment

- **AgentCore previews must be enabled per account.** Runtime, Harness,
  Gateway, Policy and Evaluation are previews that have to be turned on for
  your account in `us-west-2` before bootstrap will succeed. Agent Registry is
  GA (the `agent-registry` namespace since 2026-08-06, see
  [registry-ga-migration.md](registry-ga-migration.md)) and needs no preview
  enablement.
- **Default model of a new agent is `global.moonshotai.kimi-k3`**
  (`agent_default_model_id`, env `LAUNCHPAD_AGENT_DEFAULT_MODEL_ID`). New agents
  default to this inference profile; other models stay selectable, and existing
  agents keep their own `model_id`. Override per agent with `model_id` in the
  AgentSpec, or change the default as in
  [setup.md → Choosing models](setup.md#choosing-models--切换模型).
- **OpenAI / Anthropic models not available in this account.** The platform's
  own model calls default to OpenAI and Anthropic models (judge
  `global.openai.gpt-6.1-sol`, intents and suggested questions
  `global.anthropic.claude-sonnet-5-5`, actor, architect, assistant, …), so such
  an account sees evaluator creation refused, a degraded intent view or
  `AccessDeniedException` on those features. An administrator switches them on
  **admin → Configuration → Models** (pick, **Test**, **Save**; applies at
  once), or on the host `scripts/switch_models.py` probes the account and
  writes working substitutes to `/etc/launchpad-models.env`
  ([setup.md → Choosing models](setup.md#choosing-models--切换模型)). Claude
  Agent SDK and the Skill Lab claude / codex paths cannot move
  to another family. A new judge changes evaluation scores.
- **`make bootstrap` stops at `UpdateTraceSegmentDestination` with
  `AccessDeniedException: XRay does not have permission to call PutLogEvents on
  the aws/spans Log Group`.** The account/region never had Transaction Search
  on, so no CloudWatch Logs resource policy lets X-Ray write `aws/spans`.
  Bootstrap now places `TransactionSearchXRayAccess` before the update; on an
  older checkout, update and rerun `make bootstrap` (it is idempotent, so the
  stack and the resources already created are reused).
- **`config/launchpad.yaml` is gitignored.** It holds account ids and demo
  credentials, so it is never committed. If it is missing (fresh clone, or you
  deleted it), rerun `make bootstrap` — it is idempotent and rewrites the file
  from existing resources.
- **uv-managed venvs need `uv run`.** Run backend/infra commands through
  `uv run …` (as the Makefile does). The zip package stage additionally needs
  `pip` inside the venv — uv venvs don't ship it, so it is declared as an
  explicit dependency.

## Deploy timings & behavior

- **Deploy times vary by method:** harness ≈ 30 s (no build), zip ≈ 1–3 min
  (includes `pip install` of ARM64 wheels), container ≈ 2–4 min (CodeBuild
  docker build + push). Watch progress via `GET /api/jobs/{id}` or the agent's
  `deployment.stages`.
- **A harness publish can take several minutes.** Re-publishing a harness
  re-provisions its backing runtime; one live `UpdateHarness` took ~6 min to reach
  `READY`, so the deploy waits `harness_ready_timeout_s` (default 1200 s) and keeps
  the agent `deploying` meanwhile. If AWS is still `UPDATING` after that, the agent
  fails with `HarnessPublishTimeout … AWS may still finish it`. That is not an AWS
  failure: loading or refreshing the agent re-reads the harness — `READY` resumes
  the deploy from the stage after `deploy` (registry record, version stamp) and
  marks the agent active, a `*_FAILED` status keeps it failed with AWS's reason, and
  a harness still `UPDATING` stays as it was until the next refresh.
- **Some calls answer, others fail with `Runtime initialization time exceeded` or
  `Runtime health check failed or timed out` after about 130 seconds, and nothing else is
  wrong.** Check whether the agent's execution role may still pull the image of the version
  the endpoint serves: `ecr:BatchGetImage` and `ecr:GetDownloadUrlForLayer` on its
  repository, `ecr:GetAuthorizationToken` on `*`. AgentCore does not name the permission in
  this error. Instances that were already started go on answering, for minutes or longer, so
  a single test call can succeed; send a dozen new sessions at once. Deploying the agent
  again writes the role anew.
- **Container images run as a non-root user.** The 方式A image builds and runs as the
  user `agent` — keep that if you customize the Dockerfile.
- **A share link, an IM channel or `/v1` answers that the agent is not available**
  (`403 share.paused`, `403 agent.external_entry_paused`). The agent can run commands, or
  hands questions to one that can, and no administrator has allowed it for outside
  callers. Its detail page says why, under *Outside access*. See
  [upgrade.md](upgrade.md#outside-callers-and-agents-that-can-run-commands).
- **A share link, Slack or Feishu answers "Only text works here".** Files, images, voice
  messages and the like are not read there; the text next to them is. In Slack channels and
  Feishu groups a file is answered only when the message mentions the bot, and a Feishu file
  cannot. One person gets the sentence once in five minutes per chat. Attachments work in
  the console's chat.
- **A Feishu bot does not answer in a group.** It answers messages that mention it, in a
  topic too; @everyone and another bot's mention do not count. If it is mentioned and still
  silent, open the agent's share dialog in V2 chat: a warning there says when Launchpad
  could not find out which bot is the app's own, why, and what to do. The app also needs the
  permission to receive group messages.
- **A Claude Agent SDK agent no longer runs a Skill's script.** It reads a Skill's
  instructions and files and has no command line; the deploy log names the Skills that
  have scripts. Use a Harness with Shell selected, or Strands with the sandboxed tools.

## Registry

- **Records settle asynchronously.** A new record is `CREATING` and transitions
  to `DRAFT` a moment later — poll if you read it back immediately.
- **`DEPRECATED` is terminal.** There is no `PUBLISHED` state; `APPROVED` is the
  live state. The lifecycle is `DRAFT → PENDING → APPROVED`, and disabling a
  record moves it to `DEPRECATED`, from which it cannot return.
- Descriptor schema versions are strict (MCP `2025-07-09`, skills `0.1.0`) — the
  platform sends the exact versions the service expects.
- **A Skill import from git or a URL is refused.** The backend connects only to the public
  address it checked ([architecture.md](architecture.md#where-a-skill-download-may-connect)):
  - `host '…' does not resolve` — the name must resolve on the backend host, unless a proxy
    applies to it (git imports only).
  - `importing from git needs git 2.37 or newer` — an older git cannot be held to the checked
    address. Upgrade git, or upload the Skill as a `.zip`.
  - `A private repository needs an access token` — a credential helper, `http.extraHeader` or
    cookie file in the server's git configuration is not used. Fill in the token on the
    Registry's git import. The Create Agent wizard and **re-import** have no token field: there,
    use a `.zip`, or put the credentials in `~/.netrc` of the user the backend runs as, which
    git still reads.
  - The server's `url.<base>.insteadOf` rewrites are ignored too: enter the mirror's own URL.
  - `The git proxy setting on the server has no host name` — git would silently ignore a value
    such as `http://` and connect directly, so the import stops. Fix or remove it.
  - A URL import on a host that reaches the internet only through a proxy fails: it never
    uses `HTTPS_PROXY`. A git import does. A list in `NO_PROXY` makes the named hosts direct.
- **Re-import says the Skill was imported from a URL with a user name or password.** They are
  not stored, so the file cannot be downloaded again. Replace the files with a `.zip` on the
  record's edit page, or import again from the URL with them, under another name or after deleting
  the record. A source shown as `https://***@…` was saved before this and still holds its password;
  re-import it once, or delete the record, to remove it.
- **`'…' is a symbolic link — refused`.** A Skill may hold plain files only. Replace the link with
  a copy of the file in the repository, or upload the Skill as a `.zip` without links. This also
  applies to a repository whose root is the Skill and links, say, `CLAUDE.md` to `AGENTS.md`.
- **A Skill file contains `version https://git-lfs.github.com/spec/v1`.** Git LFS files are
  not downloaded, only their pointers. Upload the Skill as a `.zip` that has the real files.

## Evaluation & optimization

- **One active batch evaluation per account.** Runs are serialized behind an
  account lock; a submitted run reports its `queue_position` and starts when the
  lock frees. This is expected, not a hang.
- **Batch evaluation takes ~3–5 min; insights ~15–20 min.** A quick 2-item
  scoring run lands in a few minutes; a failure-analysis insights run is much
  longer. The run stays `evaluating` until CloudWatch traces are scored.
- **A/B per-arm metrics lag > 30 min for small samples.** Online-evaluation
  metrics take time to populate, so with a handful of invocations the verdict
  is honestly reported as *insufficient-data* rather than forced. Use larger
  traffic (or wait) for a real significance call.
- **A judge that needs ground truth is refused before the run starts.** A custom
  LLM-judge prompt referencing `{expected_response}`, `{expected_tool_trajectory}`
  or `{assertions}` is filled from the dataset's scenarios. Against a window /
  session scope, or a dataset carrying none of it, AgentCore throws
  `ValueError: Evaluator prompt requires: 'expected_response'` on every
  (session × evaluator) pair and the whole batch ends FAILED ~10 minutes later,
  so the console rejects the submission with `run.judge_needs_ground_truth`
  instead. Fix it by adding ground truth to the dataset scenarios
  (`turns[].expected_response` / `expected_trajectory` / `assertions`) or by
  editing the judge prompt to drop the placeholder.
- **A failed run names its cause.** A batch's `errorDetails` only counts the
  casualties ("All 30 sessions failed"); the per-trace reason is written only to
  the batch's results log stream
  (`/aws/bedrock-agentcore/evaluations/batch-evaluations/results/<workspace>`,
  stream `run-<batchEvaluationId>`). The run's error now carries both, so read the
  run row first and go to the log stream only for the remaining traces.
- **"AWS could not parse the trace data": a tracing problem in the agent, not an
  evaluator error.** The raw error is `ToolSpanMappingException`,
  `AgentSpanMappingException` or `SpanEventParsingException`: AgentCore Evaluations
  received the spans but could not read a value it needs, so those sessions are not
  fully scored. The rest of the run is scored; if no session is left, the run fails. Such a
  run cannot seed a recommendation in the architect.

  | Raw message ([AWS documentation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/diagnose-evaluation-skill-source.html)) | What could not be read |
  |---|---|
  | `Failed to parse tool_output from tool-span with spanId: X and scope: Y` | The result of a tool call |
  | `Failed to parse user_query from agent-span with spanId: X and scope: Y` | The user's question on the agent span |
  | `Failed to parse event body for span with id: X` | The body of the span's event record |

  The word after `Failed to parse` names the value, `spanId` the span to open and
  `scope` the tracing library that wrote it. AWS documents only the names above; read
  another one the same way.

  What to do: check the tracing library the agent uses, redeploy, then evaluate **new**
  sessions. Recorded sessions keep the trace data they were recorded with. For your own
  or imported code, update its OpenInference instrumentation or use the agent SDK's own
  tracing. [Where the service looks for each value](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/supported-frameworks-generic.html)
  is documented per convention.

  A known gap: `openinference-instrumentation-strands-agents` up to 0.1.10 writes no
  `input.value` when a tool is called with empty input, for example a tool without
  parameters. For OpenInference spans the service reads the arguments from that
  attribute, then from `input` in the body of the span's event record. From 0.1.11 it
  writes `{}`. Tested locally on the spans the library writes (0.1.0, 0.1.2–0.1.6,
  0.1.8 and 0.1.10 have the gap; 0.1.11 and eight later versions up to 0.1.26 do not),
  not against the service. The Launchpad templates do not use this package.
- **Harness agents are excluded from batch evaluation.** Managed-harness agents
  don't expose a span service name for trace scoping, so batch eval targets
  runtime-backed agents (`zip_runtime` / `studio` / `container`). The UI states
  this limitation.

## Knowledge Bases

- **Creation answers `202` and the data source appears a few minutes later.** A
  managed KB needs 1.5–3 min to leave `CREATING`, and its data source cannot be
  created before it is `ACTIVE`, so `POST /api/knowledge-bases` returns
  immediately and a backend thread (`knowledge._start_source_completion`) polls
  and creates the source afterwards. A backend restart inside that window kills
  the thread and leaves an `ACTIVE` KB with **zero data sources**. The detail page
  says so and offers the fix: "No data source yet. The backend creates it once the
  knowledge base turns ACTIVE (usually 1–3 min); if it never appears, repair it
  here — clicking twice cannot create a duplicate."
  (`knowledge.detail.sources.missingSource`) next to a `Repair data source`
  button, which posts `POST /api/knowledge-bases/{kb_id}/data-sources`.
  Double-clicking is safe: `_find_data_source_at` returns the existing connector
  for the same bucket/prefix instead of creating a second one.
- **A sync started too early is refused as `409 kb.sync_not_ready`.**
  `StartIngestionJob` throws `ValidationException` while the data source is still
  provisioning (not yet `AVAILABLE`) and `ConflictException` when a sync is already
  running for it; `knowledge.start_sync` catches both and answers one
  `409 kb.sync_not_ready` ("the data source may still be provisioning, or another
  sync is already running"). Wait for the source to report `AVAILABLE` — the
  console then starts the first ingestion by itself. On every *other* KB route
  those two AWS exceptions are not caught locally and reach the console through the
  global mapping instead, as `400 aws.validation` and `409 aws.conflict` (see the
  error table in [api.md](api.md)).
- **A wrong `kb_role_arn` only fails at ingestion.** `CreateKnowledgeBase` does
  not validate `roleArn`, so a KB created with a bad or under-privileged role
  still goes `ACTIVE`; the failure surfaces later as a failed ingestion job (its
  `failure_reasons` are shown per data source). The per-KB inline policy that
  grants `s3:GetObject`/`s3:ListBucket` on a BYO bucket is put on the role named
  by that same ARN (`knowledge._sync_kb_policy`), so it lands on the wrong role
  too. Missing entirely, the key is caught up front: `create_kb` refuses with
  "kb_role_arn missing from this workspace's resource map — run its bootstrap"
  rather than creating an unusable KB.

## Local dev

- **Vite auto-shifts the frontend port.** If `5173` is taken, the platform
  frontend lands on `5174` (or the next free port). Set `PLATFORM_UI_PORT` to
  pin it. The backend stays on `8000`. This applies to `make dev`;
  `start.py` uses strict ports and fails before starting if any configured
  port is occupied.
- **`422 agent.studio_retired`, or `/create/studio` opens the create page.** The Strands
  Studio canvas is retired. Existing Studio agents keep running; new ones are built with
  Strands (`zip_runtime`), your own code (`byoc`) or the managed Harness. See
  [upgrade.md](upgrade.md#the-strands-studio-canvas-is-retired).
- **`Ignoring settings of removed features: …` at startup.** Harmless: the named lines in
  `config/launchpad.yaml` or the environment belong to removed features. Delete them.

## Governance

- **A Cedar deny carries the deciding policy id.** When the gateway blocks a
  tool call in `ENFORCE` mode, the decision (and the decision log) name the
  policy that produced the DENY — use it to trace which statement fired.
- **Management is an opt-in tag, not resource ownership.** An unmanaged
  Gateway remains readable. Registry and Policy mutations require the
  Launchpad management tags. Unmanage removes only those tags and does not
  detach or delete any AWS resource.
- **Registry approval does not authorize a tool.** A Gateway-level Registry
  record publishes the entire Gateway catalog. A Harness attaches the whole
  Gateway; Cedar policies decide which exact actions may run.
- **External CUSTOM_JWT Gateways can be catalog-only.** Launchpad never accepts
  an operator JWT. Without a configured AgentCore Identity OAuth provider
  mapping, the Registry record can be approved but Harness attachment remains
  disabled.
- **Engine attachment can fail IAM preflight.** The Gateway role needs
  `bedrock-agentcore:GetPolicyEngine`, `AuthorizeAction`, and
  `PartiallyAuthorizeActions` scoped to the Engine/Gateway resources. Launchpad
  returns a remediation statement but never edits the external role.
- **A deleted Engine leaves the Gateway reference behind.** AWS keeps
  `policyEngineConfiguration.arn` after the Policy Engine itself is deleted.
  Governance shows that as `ENGINE DELETED` with the stale ARN rather than
  "not attached", refuses policy mutations with
  `governance.policy_engine_deleted`, and offers the create-and-attach form —
  confirming it creates a new Engine and overwrites the stale reference.
- **Policy decision telemetry may report unavailable.** The production parser
  stays disabled until real ALLOW and DENY Policy spans establish the preview
  field shape. The UI does not substitute local demo decisions. Promotion with
  zero evidence requires the exact Gateway name and a non-empty audit reason.

## Identity

- **`agent.inbound_issuer_mismatch` (409) on Chat, `/v1`, invoke or
  evaluation.** The agent's JWT authorizer trusts an IdP other than the
  workspace Cognito pool, and every platform invoke presents a workspace-Cognito
  token. This is a limit, not a fault: call the agent externally with a token
  from its IdP (`samples/inbound-jwt/`), or switch it to the Cognito preset or
  IAM on the agent page. The detail names both issuers
  ([identity.md §8.1](identity.md#81-inbound-auth-iam-sigv4-vs-jwt-bearer)).
- **The obo target was created with an issuer warning.** The Connection's IdP
  is not the gateway's inbound issuer. The exchange succeeds only if that IdP
  trusts the gateway issuer's tokens as subject tokens; configure that trust at
  the IdP or pick a Connection on the same issuer
  ([identity.md §8.3](identity.md#83-obo-on-behalf-of-token-exchange)).
- **`422 identity.discovery_unreachable` on a host that reaches the internet
  only through a proxy** — the backend fetches an OIDC discovery document (inbound JWT, an
  OBO Connection) by connecting straight to the public address it checked, and does not use
  `HTTPS_PROXY` / `ALL_PROXY`: a proxy would open the connection past that check. Alert
  webhooks work the same way. Allow direct outbound HTTPS (443) from the backend host to the
  IdP and the webhook hosts; there is no setting that sends these through a proxy.

## Agent-DLC: criteria, the golden set and the release gate

Most of these are refusals by design — the message names what to do instead.

| What you see | What it means → what to do |
|---|---|
| A deploy fails at `register` with `ConflictException: Concurrent update detected` | A transient AgentCore Registry conflict while it settles the record it was just handed — not an Agent-DLC problem, but it is what fails a gated deploy before the release even opens. `registry.submit_record` retries it three times (1 s / 3 s / 7 s) on AWS's own "please retry" wording; a *different* conflict (e.g. the record is already PENDING_APPROVAL) still surfaces, because that one is real |
| `422 criteria.invalid` with `detail.findings` | The criteria table breaks a rule of the methodology. `criteria.redline_judge`: a red line cannot be decided by an LLM judge — use a code assertion, a trajectory matcher or a metric. `criteria.dimension_uncovered`: every dimension needs a criterion or an explicit `n/a:<dimension>` note. `criteria.no_redline`: a table with no red line cannot be published |
| A gate criterion shows "declared gate · observed" | A judge criterion does not block until it is calibrated. Run a labelling task (Standards → Calibration) and record `aligned`; until then it is recorded, not enforced |
| `409 calibration.not_supported` | The numbers do not support calling the judge aligned. The detail carries judge–human κ, human–human κ, n and the floor. If **people** disagree with each other, rewrite the criterion — no judge can fix an unwritable rule |
| Gate verdict `INVALID` | Not a failure: the evidence cannot decide. `provenance.issues` names it — an unsigned criteria version, a run against another version or endpoint, no holdout evaluated — and each row's `reason` names missing verdicts or an undetermined share over 5%. Fix the evidence; a waiver is the wrong tool and a red line can never be waived |
| `409 golden.holdout_sealed` | The holdout is curated once and then sealed. That is what makes it a holdout; add the new cases to `dev` or `regression` |
| `409 golden.holdout_closed` | Admission and the item editor never write the holdout. Use `dev` or `regression` |
| `409 release.nothing_pending` | No candidate is waiting. In a `gated` workspace a deploy opens the release; in a `direct` one nothing is gated at all (`PUT /api/release-policies/{workspace}` → `release_mode`) |
| Signing off, rolling back or the first move to `live` takes minutes, or ends in a gateway timeout (`504`) | On platform V2 AWS prepares a snapshot of the version for the endpoint first: about 200 seconds in us-west-2, on V1 seconds. A rollback that has to give the role a permission back waits another minute. The request goes on in the backend when a proxy gives up on it (CloudFront after 60 seconds or less), and the page follows it to its end: do not repeat it, look at the live version. `GET /api/agents/{id}/release` says the same in `operation` |
| `409 release.in_progress` / `release.changed_meanwhile` | `live` of this agent is being moved by another request, or was moved after your page was loaded. Look at the live version and decide again; nothing was changed |
| `502 release.endpoint_failed` / `504 release.endpoint_slow` | AWS could not move `live`, or needs more than 10 minutes. The ledger is unchanged. Look at the live version: if it moved after all, repeating the action records it, and a rollback goes to the version before the one it serves, recorded or not |
| `409 release.not_gateable` + reason | A2A runtimes take no endpoint qualifier, system presets are released by the platform, and an agent with no deployed version has nothing to point an endpoint at |
| Gate reports "2 gate run(s) did not complete" with a telemetry timeout | The evaluation never saw the sessions. Each endpoint logs to its own group, so this is usually a brand-new endpoint that has never been invoked: invoke the agent once on that endpoint, then re-run the gate |
| `409 run.cost_over_limit` / `run.cost_confirm_required` | The workspace's spend guard. The detail carries the estimate; an administrator can start a run over the limit, and `confirm_cost: true` acknowledges the confirmation ceiling |
| `422 run.repeats_scope` | pass^k replays dataset scenarios against an agent — it cannot repeat past sessions or a log source |
| `409 watch.over_cost_ceiling` | A scheduled re-evaluation would cost more than its ceiling, so it was skipped and reported rather than spent. Raise `max_cost_usd` or shrink the split |
| A new-region workspace is `ready` but its traces, observability and evaluations are empty; bootstrap's observability stage says `unavailable · AccessDeniedException` | Transaction Search never turned on in that region. Update the workspace role (or the hub role) from the current `infra/spoke/` template — it now carries the permissions `UpdateTraceSegmentDestination` exercises on the caller's behalf — then `POST /api/workspaces/{id}/observability/repair` (administrator) re-runs just that stage. No re-bootstrap needed |
| A batch evaluation fails with `FAS credentials do not have permission to create CloudWatch log groups` | The role predates the `EvaluationResultLogGroups` statement: AgentCore creates the results log group with the caller's credentials. Update the role from the current `infra/spoke/` template |
| `409 annotation.links_not_allowed` | A prod-tier workspace does not hand out account-free labelling links: labelling there touches real customer transcripts. Invite the annotator as a member with `judge.calibrate` |
| `404 share.not_found` on an annotate link | Every unusable state is the same answer on purpose (unknown, revoked, expired, task gone, or the workspace promoted to prod). Mint a new link |
| `403 calibration.own_labels` | You produced this task's labels — as an annotator, its adjudicator, or by issuing one of its annotation links — so you cannot also rule on its judge. Have someone else with `judge.calibrate` (or an administrator) record the verdict |
| `409 calibration.not_supported` with `human_human_kappa: null` | Only one person labelled. A judge is certified against people who agreed with each other, so items with a single rater contribute nothing — get the second annotator to finish |
| `409 admission.redaction_blocked` | The PII guardrail refused this transcript, so it must not enter the golden set. The admit route computes the screening itself, so this is the answer even when the queue was never opened |
| `403 auth.permission_required` on sign / admit / calibrate | `criteria.sign`, `golden.admit` and `judge.calibrate` are granted to named people, never by role — they decide what "good" means. An administrator grants them per user |
| An agent deletes with `aws_resource_deleted: false` (a gated one, or one with Runtime Canary endpoints) | Expected, not a failure. A harness endpoint can stay DELETING for minutes and AgentCore will not delete a resource that still has one, so the console row goes immediately and the background sweep (`dlc.teardown`, every tick) finishes the AWS side. Nothing to do; `teardown_pending_at` cleared (and `endpoint_mode` back to `default`) on the deleted row is the sweep's receipt |
