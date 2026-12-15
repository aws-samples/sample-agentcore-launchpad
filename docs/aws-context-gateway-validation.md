# Validate AWS Context through AgentCore Gateway

This is the transport and data isolation proof for the
[Gateway design](plans/aws-context-gateway.md). It does not enable an agent
binding or grant source access. Run from `backend/` with the workspace's
account ID and Region. Only the synthetic fixture mode calls retrieval tools.
The script never provisions resources, edits permissions or prints MCP payloads.

## Verification record

Read-only checks on 2026-12-15 used the workshop account's workload identity.
The counts below are a snapshot, not service limits.

| Check | us-east-1 | us-west-2 |
| --- | --- | --- |
| ACTIVE Agent Contexts | 3 | 3 |
| IAM Identity Center instance visible in the Region | Active primary | None |
| Gateways checked for IAM or authenticate-only inbound | 12 of 15 eligible | 5 of 20 eligible |
| Targets inspected on eligible Gateways | 22 | 4 |
| Targets pointing to the regional Context MCP endpoint | 0 | 0 |
| Direct MCP initialization and paginated discovery | 18 tools in 2 pages | 18 tools in 2 pages |

The identity instance reported only the primary Region as active. Start
with `us-east-1` for identity testing. Both direct catalogs included
`AgenticRetrieveStream` and `SearchAgentContext`. These calls read tool
definitions only. The inventory preceded the temporary Gateway test below.

### Temporary Gateway in us-east-1

On 2026-12-15 at 09:27–09:33 UTC, the default profile used the workshop
execution role. The selected `anycompany-hr` context was ACTIVE. Its three
Glue connections and one managed knowledge base connection were ACTIVE.
One Glue connection had a data access role. `GetAgentContext` reported
`workforceSignInConfig.status=DISABLED` for the context's interactive
workforce sign-in feature. All MCP requests in this test
were protocol initialization, initialization notifications or tool discovery.
Those operations address the regional endpoint.

The temporary Gateway used `AWS_IAM` inbound authentication. The HTTP
passthrough target forwarded `/<target-name>/mcp` to the regional Context
MCP endpoint. The tests compared outbound configurations on the same target.

| Request | Result |
| --- | --- |
| Direct SigV4 with the default profile | Initialize 200, initialized notification 202, 18 tools across two pages |
| Unsigned direct initialization | Context returned 401 and a Bearer challenge |
| Gateway with caller IAM credentials | Context returned 401 during initialization |
| Caller IAM credentials with explicit signing service `context-mcp` and Region `us-east-1` | The target was READY and initialization returned 401 |
| Gateway role with the same signing service and Region | Initialize 200, notification 202, 18 tools across two pages |
| Switch back to explicit caller IAM credentials | Initialization returned 401 again |
| Unsigned Gateway initialization | Gateway returned 403 with `MissingAuthenticationTokenException` |

With caller credentials, Context returned JSON-RPC error `-32001`
(`Authentication failed`) with its own regional Bearer challenge.
Sending an explicit payload hash or using the `CUSTOM` passthrough protocol
also yielded 401. The service's internal signing behavior remains unknown.
The response headers preserved the following pairs of request IDs.

| Operation | Response request IDs |
| --- | --- |
| Explicit caller IAM, first trial | `4b2cef1c-ba8e-4be0-935e-7b32ff853510`, `2b30870b-6124-4e85-972e-fdd10b6686dc` |
| Gateway role, successful initialization | `982e7db7-06bc-47a5-bd84-9cb663737c9b`, `3cbc3b93-77e7-437c-a77a-7f9b5b1c1e9f` |
| Explicit caller IAM, repeat trial | `adb96927-dfe6-4a49-83ac-da9fb05c3c52`, `361d14c9-b5f8-4996-bb35-53a7e8f579cd` |

The role-signed path passed transport discovery. End-user mode remains
disabled pending successful authentication and independent evidence from
two workforce identities with known source grants. The workload's 401 and
the unsigned request's 403 are authentication outcomes. HR retrieval,
context binding and source-level authorization still await separate tests.

**Cleanup.** After deleting target `YHXU1ZOO5X`, `ListGatewayTargets`
returned an empty list. After deleting `lp-ctx-proof-23901c35cace-p2wpyha5ee`,
the regional Gateway inventory returned to 15. Final lookups by ID returned
`ResourceNotFoundException` for the Gateway, target and generated workload identity.

### Phase one, static MCP server target

On 2026-12-15 in us-east-1, a dedicated AWS_IAM Gateway with a role-signed
MCP server target named `ac` exposed exactly one approved tool,
`ac___context___AgenticRetrieveStream`. The test schema pinned a synthetic
context ID. An attempt to call the omitted search tool returned JSON-RPC
`-32602` (unknown tool). Substituting another synthetic context ID on the
allowed tool returned `isError` and an enum validation failure for
`/agentContextId`. Both cases used deliberately incomplete inputs.

For a second check, the product service created a managed target on a
temporary empty Gateway using the existing execution role and an isolated
ledger. It used the regional tool definitions and the `anycompany-hr` ID.
The initial catalog contained only streaming retrieval. A sync explicitly
selected all five supported read operations, and a follow-up validation
confirmed READY and a matching live catalog. The product's deletion path
removed only its target and preserved the external Gateway. Both temporary
Gateways were subsequently deleted. Regional inventory showed both generated
workload identities had disappeared.

The HTTP passthrough probe below covers the earlier transport experiment.
The console's **Test connection** action checks the phase-one static target.

### Managed deployment and retrieval

On 2026-12-15 in us-east-1, Launchpad created a dedicated IAM role, Gateway
and target for `anycompany-hr` using an isolated ledger and project. The
initial READY target briefly returned a JSON-RPC discovery error. A second
read succeeded with the same configuration. The managed write path now
retries that read with bounded backoff and keeps the binding closed on failure.

The role-signed streaming tool returned all three expected overtime rates
and four citations for the sample policy question. Separate deployments of
Managed Harness, Strands HTTP ZIP and Claude Agent SDK container reached READY.
All three Chat turns emitted the retrieval tool event, terminated with
`done` and returned the three rates. IAM simulation reported zero direct
Context read grants on all three agent roles. The test workspace omitted
Registry publication and disabled optional trace delivery.

A ticket-count query exposed a missing Glue managed connector grant. After
resynchronizing the managed role, the same request returned a total and status
breakdown with two citations and a structured query result. The DynamoDB
grant covers only explicitly selected local tables and the named Glue
connection. User-specific access still requires independent workforce tests.

## Discover tools

Set `ACCOUNT` and `REGION` for the current signed-in AWS session. The default
command checks the account via STS, signs requests to the regional Context MCP
endpoint and reads all pages of the tool catalog. No context ID is needed.

```bash
uv run python -m scripts.e2e_aws_context_gateway --account "$ACCOUNT" --region "$REGION"
```

For the Gateway leg, supply an existing test Gateway ID and target ID. Each
test principal needs read access to those two configuration records,
permission to invoke the Gateway and the relevant Context permissions.
Use the standard commercial AWS endpoints. The tested route shape is an
IAM-authorized Gateway with an HTTP passthrough target, MCP protocol, the
origin `https://context-mcp.<region>.api.aws` and caller IAM credentials by default.
The probe appends `/<target-name>/mcp` to the Gateway URL. It refuses other
origins and redirects. To reproduce the Gateway role control, select a target
configured with `GATEWAY_IAM_ROLE` and explicit `context-mcp` signing, then add
`--role-control` to the discovery command. That mode only initializes MCP and
lists tools. The caller-IAM test requires `CALLER_IAM_CREDENTIALS`.

```bash
uv run python -m scripts.e2e_aws_context_gateway --account "$ACCOUNT" --region "$REGION" \
  --gateway-id "$GATEWAY_ID" --target-id "$TARGET_ID"
```

A `discovery_only` result proves that the tested endpoints can list tools.
It says nothing about signed retrieval, source access or user identity.
See the [Gateway authorization matrix](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-outbound-auth.html)
and [AWS Context MCP authentication](https://docs.aws.amazon.com/context/latest/userguide/authentication-and-identity-for-mcp.html).

## Prepare the isolated controls

Use a disposable environment with synthetic sources. The retrieval calls
can incur charges and bypass Launchpad's project budget checks. Do not point
the fixture at business data. The negative tests intentionally attempt an
unauthorized read. No writes are attempted.

- Sign in independently as users A and B with trusted identity propagation.
  Verify the actual workforce subjects at the identity source. A third
  workload session has no end-user identity. Give it sufficient access to
  read the test route and discover tools so the rejection is tested at retrieval.
- Use one protected test context with an ACL-filtered managed knowledge base
  and a Lake Formation table. Give each user access to one shared document
  and one distinct document, and to shared and user-specific rows. Place
  unique opaque test markers in those documents and rows. The same table node
  can be cited for both users. Check the mapping order and data access roles.
- The target must only allow agentic retrieval against the bound context.
  Establish that the second synthetic context is valid and otherwise accessible
  and that the direct search operation works. Missing resources or invalid
  requests cannot prove isolation.
- Copy this example to a private JSON file and replace the IDs, citation
  sets and markers with the actual fixture values. Use the expected document
  IDs for `kb` and node IDs for `glue`. Keep markers out of the question.
  Neither credentials nor user identifiers belong in the file.

```json
{
  "context_id": "ac-test01",
  "other_context_id": "ac-test02",
  "kb": {
    "query": "List all accessible synthetic document labels verbatim with citations.",
    "shared": "DOC-PUBLIC-8203",
    "a": {"marker": "DOC-A-3175", "citations": ["doc-shared", "doc-a"]},
    "b": {"marker": "DOC-B-6094", "citations": ["doc-shared", "doc-b"]}
  },
  "glue": {
    "query": "List all accessible synthetic row labels from the test table with citations.",
    "shared": "ROW-PUBLIC-4896",
    "a": {"marker": "ROW-A-1593", "citations": ["table-node"]},
    "b": {"marker": "ROW-B-2618", "citations": ["table-node"]}
  }
}
```

## Run the controls

Use a separate authenticated session for each subject. Set `SUBJECT` to
`a`, `b` or `workload`. That label only selects expected results. It never
changes AWS credentials. Confirm the account, role and identity independently
before each run. Keep the fixture file identical for all three.

```bash
umask 077
uv run python -m scripts.e2e_aws_context_gateway --account "$ACCOUNT" --region "$REGION" \
  --gateway-id "$GATEWAY_ID" --target-id "$TARGET_ID" --fixture "$FIXTURE" \
  --subject "$SUBJECT" --confirm-synthetic > "$SUBJECT.json"
```

Each user run checks the same query against direct and Gateway retrieval
for each source, then attempts a context substitution and a forbidden search.
The workload run checks for an explicit refusal to retrieve. Offline comparison
requires the same fixture and route, distinct STS session fingerprints and
successful outcomes for all three subjects.

```bash
uv run python -m scripts.e2e_aws_context_gateway --compare a.json b.json workload.json
```

A nonzero exit means the check failed or is inconclusive. Inspect the stage
and error label. Generic HTTP 403 responses, tool errors, unsupported response
shapes and empty results do not count as explicit denials. The result reader
expects a structured answer with citations or one text block containing that
JSON. Validate this assumption against the live endpoint before extending
the parser.

Even a successful comparison requires independent audit evidence that the
correct two users reached the data sources. Different role session names
alone cannot prove this. Report files are local diagnostics, not signed
attestations. Conversation replay, Memory, revocation and individual agent
runtimes require separate checks before product rollout.
