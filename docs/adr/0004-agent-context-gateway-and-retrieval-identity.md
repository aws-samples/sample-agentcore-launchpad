# Share Agent Context targets and choose whose permissions govern retrieval

For new Agent Context bindings, Launchpad will default to a reusable AgentCore
Gateway target so tool access can be governed across agents. The agent
creator must explicitly choose **Agent identity** for shared access or
**End-user identity** for access governed by the person asking the question.
Existing direct bindings keep the behavior in [ADR 0003](0003-agent-context-reads-under-the-agent-identity.md)
until their owners explicitly migrate them. A stricter
[access requirement](0005-agent-context-user-access.md) must account for
incompatible direct bindings before it can take effect.

## Consequences

- Share one logical target per Gateway, Agent Context and identity mode. The
  [regional MCP endpoint](https://docs.aws.amazon.com/context/latest/userguide/mcp-server.html)
  serves multiple contexts and accepts the context ID as input. Enforce the
  bound ID independently of the model and refuse activation if a caller could
  substitute another ID. A target name or a prompt cannot enforce this boundary.
- The Agent Context detail page will support linking an existing Gateway,
  creating a target, synchronizing tools, checking status and unlinking the target.
- Gateway policies govern tool calls. For end-user access, the retrieval request
  must also carry a trusted user identity through AWS Context to the data sources.
  If that identity is unavailable, Launchpad must refuse retrieval and must never
  retry with shared credentials.
- For an Agent Context that requires per-user access, the Playground and Agent
  Chat must enforce the same data access rules. A workspace credential alone
  cannot authorize a Playground query on a person's behalf.
- The [management plan](../plans/aws-context-gateway.md) covers ownership,
  visibility, tool approval and migration of dependent agents.

## Considered options

Keeping only direct, agent-signed retrieval would preserve unattended workflows
but give everyone using an agent the same source permissions. Requiring a user
for every binding would exclude workloads that legitimately use shared data.
