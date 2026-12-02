# Delegation and Agent tools are two capabilities over one call core

An agent can reach other agents in two ways: **Agent tools** (specialists the creator
picks at build time, each exposed as its own named tool) and **Delegation** (two generic
tools, `discover_agents` and `call_agent`, that find specialists in the Registry at
question time). We keep them as two separate capabilities in the wizard, because they
show the model differently shaped tools (N named tools vs. two generic ones), and one
toggle with a "static/dynamic" mode made the form incoherent. Both still run on one
in-runtime call implementation (the Agent tool `launchpad_call_agent`, extended with a
Harness branch) and share one `agent_tool_depth` counter and `AGENT_TOOL_MAX_DEPTH`, so
a chain that mixes the two is bounded by one Hop limit. A delegating agent must itself
serve the `http` protocol: the depth only travels in the `{prompt, agent_tool_depth}`
payload, and standard A2A `message/send` carries no depth, so an A2A-protocol router
could loop unbounded. A2A- and MCP-protocol agents are therefore leaf Specialists only.

## Considered Options

- **Copy the `front-desk` sample code.** Rejected: it does not parse SSE (streaming
  Strands agents break `json.loads`), ignores the `live` qualifier (bypassing the
  Agent-DLC gate), drops the human actor, and has no depth guard.
- **One "call other agents" capability with a static/dynamic switch.** Rejected for the
  form and tool-shape reasons above.
- **Carry depth in A2A message `metadata`.** Rejected: a non-standard extension that
  external A2A clients never send, so it cannot be relied on to stop loops.
