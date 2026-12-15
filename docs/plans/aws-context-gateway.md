# Managing AWS Context through AgentCore Gateway

**Status** — Phase one implements shared access through a dedicated Gateway
and static MCP target. The us-east-1 trial verified scoped discovery and
target lifecycle. End-user access still requires a working transport and
two-user source checks. See the [technical verification record](../aws-context-gateway-validation.md#phase-one-static-mcp-server-target).

New agent bindings will use a reusable [AgentCore Gateway target](https://docs.aws.amazon.com/context/latest/userguide/use-aws-context-with-agentcore.html)
by default. For protected contexts, [end-user identity](https://docs.aws.amazon.com/context/latest/userguide/pass-user-identity-through-to-context.html)
must reach the source on each retrieval. Existing compatible direct bindings
stay in place until explicitly migrated.

[ADR 0004](../adr/0004-agent-context-gateway-and-retrieval-identity.md) records
the target and identity choices. [ADR 0005](../adr/0005-agent-context-user-access.md)
defines the minimum access requirement. The [architecture guide](../architecture.md#aws-context)
describes the current direct integration.

## Two decisions on every request

First check whether the caller may use the project, agent, target and operation.
Then use the selected identity to query AWS Context. The source determines
which data that identity can read. A successful tool invocation alone cannot
prove that user permissions reached the source.

| Context requirement | Agent identity | End-user identity | Playground |
| --- | --- | --- | --- |
| Shared access | Allowed | Allowed | Subject to project and context access |
| User identity required | Refused | Required | Same trusted identity requirement as Chat |

For example, a sales manager and a representative can use the same agent and
target. With end-user access, a regional total must reflect only the records
each is allowed to see. If the representative reopens a manager's conversation
by ID, deny the read before loading any messages or Memory.

## AWS resources and responsibilities

Use the workspace account and Region for both the Agent Context and Gateway.
An organization-wide IAM Identity Center instance can supply identities when
its regional availability and trust configuration have been verified. Check
the identity store and role trust separately from permissions to call the
context. Follow [Governing access](https://docs.aws.amazon.com/context/latest/userguide/governing-access.html)
for the identity and source configuration.

| Owner | Responsibility |
| --- | --- |
| Enterprise administrators | Configure the IdP, IAM Identity Center, trusted identity sources, Lake Formation grants and document ACLs |
| Launchpad | Check Region, roles, trust and source permissions, identify missing prerequisites and explain how to fix them |
| Launchpad administrators | Explicitly request creation or updates of Launchpad-managed Gateways, targets and dedicated roles |
| External resource owners | Maintain external Gateways, targets, Agent Contexts and source connections |

Viewing a page or running a configuration check cannot modify these resources.
Launchpad never automatically edits enterprise permissions or third-party
configuration. Preserve existing Gateway authorizers and policies when choosing
a compatible Gateway.

Initially support Bedrock Managed Knowledge Bases and Glue Data Catalog with
Lake Formation. Verify each additional source type before enabling it. If a
context mixes validated sources with an unverified source, keep end-user mode
unavailable for the entire context. Explain which connection blocks activation.

Check each [connection's identity requirements](https://docs.aws.amazon.com/context/latest/userguide/identity-user-level-access.html).
Managed Knowledge Bases use the trusted user's email for document ACLs.
Missing email can yield a successful response containing only unrestricted
documents. Glue relies on Lake Formation grants and does not require email.
If the identity is lost, a query can use the grants of the connection's data
access role or the caller. Check those grants for unintended shared access.
When several connections reach the same data, verify the effective mapping
order against the [identity propagation recommendations](https://docs.aws.amazon.com/context/latest/userguide/identity-propagation-recommendations.html).

## Who can use a context

Administrators set visibility to **All projects**, **Selected projects** or
**Administrators only**. Newly managed contexts start with administrators only.
Existing contexts retain their current visibility until an administrator changes
it. Apply visibility to discovery, details and binding, including direct requests
by ID. A project grant never overrides source permissions, even for administrators.

Administrators manage trusted identity propagation, access requirements, targets
and tool approvals. Developers with deployment permission can bind an available
context and narrow the approved tools. Authorized members can use Chat and the
Playground under the context's access rules.

## Target ownership and isolation

Reuse a logical target only for the same Gateway, Agent Context and identity
mode in the workspace. Enforce the bound context ID through IAM, Gateway policy
or a trusted proxy. Test that changing the ID to another accessible context fails.
Do not enable a target whose scope cannot be enforced.

| Operation | Created by Launchpad | Externally managed |
| --- | --- | --- |
| Associate, validate, inspect status | Yes | Yes |
| Change AWS configuration | Administrator | External owner only |
| Unlink from Launchpad | After dependency checks | After dependency checks |
| Delete the AWS target | Separate explicit confirmation after dependency checks | Never |

Before association, check the context scope, identity mode and allowed tools.
Unlinking a target leaves the underlying Gateway intact.

## Tool discovery and approval

Use [Gateway synchronization](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html)
for eligible MCP targets. For HTTP passthrough, expose discovery and validation
only where supported. Keep external targets read-only. Discovery never expands
the approved set. New tools require review, and an agent may use only a subset
of the administrator's approved tools.

| Operation | Initial policy |
| --- | --- |
| `AgenticRetrieveStream` | Enabled by default |
| `AgenticRetrieve` | Optional |
| `SearchAgentContext`, `TraverseAgentContext`, `ExecuteSql` | Explicit administrator approval |
| `RetrieveKnowledgeBase` | Disabled by default |
| Changes to context content, including change sets | Prohibited |

## Changing access and retiring targets

Before tightening access or unlinking a target, check dependencies across the
workspace. Show affected agent counts, identity modes and invocation paths.
Keep hidden agents anonymous. Guide operators through individual redeployments.
Check actual AWS permissions for residual direct access, including existing
agent roles. Keep migration incomplete while any incompatible path remains.
Block target deletion while references remain.

Provide an emergency disable action to block affected access immediately.
Distinguish blocking calls in Launchpad from verified denial of direct AWS
access. Report any outstanding path until enforcement is confirmed.

## Console

- **AWS Context → Gateway** shows associated Gateways, target status, retrieval
  tools, synchronization or validation actions and dependent agents.
- **AWS Context → Access & Identity** shows the minimum identity requirement,
  project visibility, identity provider and access checks.
- **Workspace Settings** configures trusted identity sources. **Governance**
  exposes Gateway policies and audit evidence.
- **Agent Wizard** offers the context, eligible identity modes and approved
  tools without requiring developers to configure the underlying Gateway.
  Lock the identity choice when user identity is required and explain why.
  Show the identity provider, Gateway and target readiness, and a test action.
  Keep technical details under advanced settings. Revalidate the configuration
  on the server at save and deployment time.
- **My Connections → Enterprise identities** shows the linked workforce account,
  workspace, provider, authorization state, expiry and contexts using that
  identity. Users can reauthorize or unlink it. Require fresh authentication
  when switching accounts. Never merge accounts by email alone.

## Authorizing a question

For end-user mode, initially accept only authenticated Chat and Playground
requests. Reject API keys alone, anonymous shares, evaluation replays, canaries,
agent-to-agent invocations and channels without trusted identity propagation.
Apply the restriction even when a caller can bypass the console router.

1. Check the signed-in user, project, agent or Playground, context and requested
   operations. For end-user access, look for a valid trusted session for this
   Launchpad user, workspace, identity provider and trust configuration.
2. If possible, silently exchange an eligible enterprise sign-in for a trusted
   session. Otherwise show an authorization card before invoking the model.
   A user with a local account can link a workforce identity separately.
3. Preserve the question and pending attachments during interactive authorization.
   After the same user returns to the original conversation, let them confirm
   sending. Do not automatically replay the turn or its attachments.
4. Reuse a valid session across eligible agents in the same workspace. Recheck
   project, context and tool access on each request. Changing projects never
   transfers the previous project's grants.

Keep short-lived credentials out of browser storage, model inputs, tool arguments,
transcripts and traces. Renew before expiry when allowed. On expiry, try renewal
once and require authorization again if it fails. Signing out clears credentials
available to that session. Unlinking blocks further use and revokes grants where
supported. Disabling a user blocks new calls immediately. Invalidate cached
credentials when trust settings change. Enforce these checks independently of
the expiry of previously issued AWS credentials.

The [IAM Identity Center guide](https://docs.aws.amazon.com/context/latest/userguide/identity-idc-registration.html)
describes how an application can exchange a user token and establish an
identity-enhanced role session. A successful console SAML sign-in alone does
not establish that AWS session. Verify that the provider is available in the
context's Region and that the context trusts the identity source.

## Release scope by agent type

| Agent type | Agent identity | End-user identity |
| --- | --- | --- |
| Generated Strands HTTP ZIP | First phase | First end-to-end proof |
| Managed Harness | First phase | Enable after path-specific verification |
| Claude Agent SDK container | First phase | Enable after path-specific verification |
| Studio and BYOC | Out of scope | Out of scope |

Disable unverified combinations in the wizard with a reason. Reject them on
the server as well. Keep the direct integration available to compatible existing
agents under the migration rules above.

## Validation and failure handling

Before enabling a protected context, administrators must verify all three layers.
Developers may test their own access. A test must never impersonate another user.

| Check | Evidence |
| --- | --- |
| Configuration | Region, target, IAM permissions, identity source and trust relationships match |
| Connectivity | Gateway invocation, tool discovery and actual retrieval succeed |
| Isolation | Two users receive the expected different results, missing identity is refused and substituting another context ID fails |

Use the following cases to test the boundaries of a protected binding.

| Scenario | Expected result |
| --- | --- |
| The same person uses a second eligible agent in the same workspace | Reuse a valid workforce session and recheck this agent's permissions |
| A different account opens the original turn's event stream | No prior events, pending authorization links or new tokens are delivered |
| A caller supplies a username with an API key | Refuse before model invocation |
| An agent calls a protected specialist outside the console | Refuse even when a calling agent passes a user name |
| Tool discovery finds a new operation | No agent receives permission through synchronization alone |
| The project loses access while the user's enterprise session is valid | Refuse new retrieval and protected history access |
| An old direct binding can still read the context as a role | Migration remains incomplete |
| A caller invokes a tool the agent was not granted, including a write tool | Deny the operation even if the caller knows the tool name |
| A context gains an unverified connection | Block end-user retrieval until source coverage has been verified again |

Show an explicit denial for insufficient permissions. Distinguish an unavailable
Gateway, a context that is not ready and a successful search with no accessible
results. Offer retry for temporary failures. If only some sources succeed, mark
the answer incomplete and use only their results. Never present a model response
as grounded in enterprise data when retrieval did not run.

## Previously retrieved content

Recheck the user's eligibility before opening a protected conversation or
accessing citations and retrieved results. Enforce the same checks on stream
reconnection, conversation continuation and reuse of cached results or Memory.
After access is revoked, block those reads and exclude the content from future
model inputs. Keep stored records subject to the platform's retention rules.

Context eligibility alone cannot establish that every row or document remains
readable after a source permission change. If current source access cannot be
verified, retain the record but hide the affected answer and its citations.
Keep them out of subsequent prompts and Memory. Offer a new retrieval under
the user's current permissions. Some past answers may therefore be unavailable
even to the original user.

## Audit, observability and project budgets

Record the current caller's internal identifier, workspace, project, context,
target, identity mode, operation, duration, outcome, error code and request
correlation IDs. Use the authenticated caller even when a conversation has an
older owner. Distinguish an authorization failure before invocation from a
completed retrieval with no accessible results. A Gateway metric alone cannot
attribute a request to a person.

By default, exclude questions, answers, SQL and document bodies from audit
events. Never include credentials or tokens. Users can inspect their own
access outcomes. Administrators see redacted operational evidence. These
rules apply to audit data independently of conversation retention.

Use the existing project budget checks for Chat, Playground and billable
access tests. Report call counts, latency, failure rate and attributable
cost in the existing views. Count Gateway spend once, including when it is
already attributed to the invoking agent. Label unavailable amounts as unknown
and incomplete totals as partial. A budget check alone does not establish the
price of a retrieval.

## Verification and delivery

### Prove identity propagation before enabling a path

Run the proof in an isolated environment with synthetic data and two separately
authenticated test users with different grants. Establish a direct baseline
for each user using a trusted session. Repeat the same queries through the
Gateway. Compare authorized records and citations against the known grants,
since generated wording can vary. A successful status or two equally empty
responses cannot establish isolation.

| Test | Required evidence |
| --- | --- |
| Managed Knowledge Base | Each user sees the expected shared documents and only the restricted documents their ACL permits |
| Glue and Lake Formation | Each user sees only the expected records or aggregates under their data grants |
| Missing or expired identity | No retrieval under a shared role, including after a renewal failure |
| Altered context ID or forbidden operation | Denial even if another context or tool is independently reachable |
| Session or entitlement change | No replay of another user's stream, historical data or Memory after access is lost |

First test the [HTTP passthrough path](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-http-passthrough.html)
with IAM authentication and caller credentials. Verify Context MCP signing,
identity propagation to the source and enforcement of the context and tool
restrictions independently. If that path fails, evaluate a controlled signing
proxy against the same tests. Keep every unproven combination disabled.
Local tests and Gateway readiness checks do not replace the live proof.

### Release phases

| Phase | Deliverables | Acceptance and rollback |
| --- | --- | --- |
| 1 | Agent identity, target governance and migration tools | Prove context and tool isolation, preserve compatible direct bindings and allow operators to disable a new target |
| 2 | IAM Identity Center, protected Playground and generated Strands Chat | Verify both entry points with the two-user tests and disable any failing path without relaxing the context requirement |
| 3 | Managed Harness and Claude SDK end-user access, IAM federation and third-party sources | Verify each additional combination separately and withdraw it independently on failure |

Never roll a protected binding back to shared credentials. If no verified
end-user path remains available, block access and explain what needs repair.
