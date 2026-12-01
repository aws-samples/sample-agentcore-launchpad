# AgentCore Launchpad

One console over the real Amazon Bedrock AgentCore services, where members create,
deploy, invoke and observe agents.

## Language

### Agent-to-agent delegation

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
