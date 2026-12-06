# An Agent Context is read under the agent's own identity, not the end user's

AWS Context authorizes every retrieval for the identity that signs the request, and a
caller sees only what that identity may see. An agent bound to an Agent Context signs
with its own execution role. That role is granted the AWS Context read actions on that
one Agent Context's ARN, and read on each data source AWS Context reads with the
caller's credentials (a connection without a data access role). There is no
per-member sign-in, consent card or token broker. This is a deliberate break from the
legacy Context layer (COA), which reached COA with each member's own OAuth token.

## Considered options

- **Per-member identity, as COA did.** AWS Context scopes results to a person only
  when the request is signed as that person: a session that carries their trusted
  identity (IAM Identity Center trusted identity propagation) or workforce sign-in
  through a federated role. Either way, every invoke entrance would need to carry that
  identity, and console members would need to be Identity Center users. Deferred, not
  rejected.

## Consequences

- Every caller of an agent sees the same Agent Context content. Who may use the agent
  is the access control, not who is asking.
- With no per-member token, nothing gates a turn. An Agent Context agent works on every
  entrance the COA one was refused on: `/v1`, evaluation replays, canaries / A-B, and
  as a Specialist under Delegation or Agent tools.
- The grant must live on a per-agent execution role. In a workspace that runs agents on
  one shared role, the grant would open the Agent Context to every agent, so binding is
  refused there.
- Moving to end-user identity later changes the IAM model, every invoke entrance, and
  which entrances may call the agent. It is a migration, not a toggle.
- AWS Context reads a connection's source as the caller unless the connection has a
  data access role (forward access sessions; found live 2026-12-05). So the agent's
  role also reads those sources directly: the knowledge base (`bedrock:Retrieve`,
  `GetDocumentContent`), and the Glue database with its tables' S3 prefixes. The save
  path resolves them from the Agent Context; a changed connection needs a re-publish.
  A connection with a data access role needs no grant, and Lake Formation tables need a
  Lake Formation grant the platform does not make.
