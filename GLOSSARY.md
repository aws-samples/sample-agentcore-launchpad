# AgentCore Launchpad

One console over the real Amazon Bedrock AgentCore services: an agent is created,
deployed, invoked and observed through a single control plane.

**Agent**:
What the console creates, deploys, invokes and observes. Chinese UI copy always calls it
智能体; product and proper names keep the English word (Agent SDK, Agent Context, Agent
IDE, Agent-to-Agent), and only the glossary entry gives both, as 智能体（Agent）.
_Avoid_ (in Chinese copy): Agent, 代理, 助手

## Runtime platform

**Platform version**:
The AgentCore Runtime generation an agent runs on — V2 (snapshot-started microVMs),
the default for every new agent, or V1, which is being retired: no new agent chooses
it. Distinct from a runtime *version*, which is one immutable configuration snapshot
of a runtime.
_Avoid_: runtime version (for this meaning), V2 runtime

**CPU architecture**:
The instruction set an agent's runtime executes — ARM64 (the default) or X86_64 (V2
only). Fixed when the runtime is created; an agent never changes it.
_Avoid_: architecture (unqualified — it already names the architecture doc and the
Architect assistant), arch, platform

## Agent harnesses

**Strands Harness**:
A ready-made agent loop that developers include in their application. It
coordinates model calls, tool use and conversation context.

**Managed Harness**:
An agent harness that Amazon Bedrock AgentCore runs and maintains from the
agent creator's configuration.

## File system mounts

**VPC mount**:
An S3 Files or EFS access point mounted through the file system's mount targets, from
an agent placed in a VPC by a network profile.
_Avoid_: BYO mount (when the route matters), private mount

**Endpoint mount**:
An S3 Files or EFS access point mounted through the service's regional endpoint, from
a PUBLIC agent on platform version V2 — no subnets, security groups or mount targets.
_Avoid_: PUBLIC mount, public file system, internet mount

## Agent credentials and permissions

**AgentCore workload identity**:
The identity that represents an agent when it requests credentials from
AgentCore Identity to call other services.
_Avoid_: **Agent identity**, **End-user identity** (both are retrieval modes)

**Execution role**:
The IAM role that AgentCore assumes on an agent's behalf. Its policies grant
the agent permissions to use AWS resources.
_Avoid_: **AgentCore workload identity**

## Business context

**Agent Context**:
An AWS Context resource that maps a business's data and documents (terms, metrics,
rules and the relationships between them) for agents to retrieve from. An agent can
bind to at most one.
_Avoid_: Context layer (that is the legacy COA integration), knowledge base, namespace

**Agent Context target**:
A retrieval route through one Gateway to one **Agent Context** in one identity
mode. Multiple agents can share that route.

**Agent Context visibility**:
The set of projects whose members can discover and bind an **Agent Context**.
Reading source data also requires the appropriate access to that data.
_Avoid_: Shared access (an identity choice)

**Agent identity**:
An access mode in which an agent reads an **Agent Context** on its own behalf.
The permissions used for retrieval are the same for every person using that agent.

**End-user identity**:
An access mode in which an agent reads an **Agent Context** on behalf of the
person asking the question. Each source uses that person's trusted identity to
limit what it returns.

**Shared access**:
An access requirement that lets an agent creator choose either **Agent identity**
or **End-user identity** for an **Agent Context**.
_Avoid_: Public access

**User identity required**:
An access requirement that permits only **End-user identity** for an
**Agent Context**, including questions asked in the Playground.

**Context layer**:
The legacy integration with a separately deployed Context Ontology Accelerator (COA),
reached with each member's own sign-in. Existing agents keep it; no new agent binds to
it. Being replaced by Agent Context.
_Avoid_: Context layer (for an Agent Context), COA namespace (for an Agent Context)

## Tool policies and releases

**AWS Greenlight for Agents**:
The AWS service that translates business rules into policies governing an
agent's tool calls and checks those policies before enforcement.

**Release gate**:
The Agent-DLC decision on whether a candidate agent version may serve live
traffic, based on evaluation evidence and release criteria.

## Chat attachments

**Unread page**:
A page of a PDF attachment that shows something the agent did not get, because only the
PDF's text is sent and the page has none that can be read, or only a header, page number
or watermark on a scan. A blank page is not one.
_Avoid_: skipped page, empty page, missing page

## Agent-to-agent delegation

**Delegation**:
An agent capability that lets an agent find other agents in the Registry at question
time and hand a question to one of them. Any agent may have it, alongside its own tools.
_Avoid_: A2A option, router mode, sub-agents, handoff

**Routing agent**:
An agent whose only capability is Delegation and whose prompt is the routing preset; it
has no domain knowledge of its own. It is an ordinary agent, not a separate agent type.
_Avoid_: Router type, front desk (that is one demo instance), orchestrator

**Agent tool**:
Another agent wired into an agent as a named tool when the agent is built, picked by
the creator rather than found in the Registry. The static counterpart of Delegation.
_Avoid_: Sub-agent, agent-as-tool (as a UI label)

**Specialist**:
An agent that a delegating agent hands a question to.
_Avoid_: Sub-agent, worker, downstream agent

**Agent card**:
The Registry record describing an agent to other agents: name, description, skills, and
the transport it is called over.
_Avoid_: Business card, A2A record (a card need not use the A2A wire protocol)

**Transport**:
The wire protocol an Agent card declares for calling its agent: standard A2A JSON-RPC
(`a2a-jsonrpc`) or the platform's own invoke (`agentcore-http`).
_Avoid_: Protocol (ambiguous with the runtime's server protocol)

**Discoverable**:
Of an Agent card: APPROVED in the Registry, in the delegating agent's own project (or,
outside isolated projects, in no isolated project), and callable with the delegating
agent's IAM identity. A delegation allow-list can narrow this set but never widen it.
_Avoid_: Published, listed

**Delegation allow-list**:
An optional set of agents a delegating agent is limited to; an empty allow-list means
every discoverable card.
_Avoid_: Whitelist, pinned specialists

**Hop limit**:
The maximum depth of a chain of agents calling agents, counted the same whether each
call is an Agent tool or Delegation; a call beyond it is refused.
_Avoid_: Recursion depth, max depth
