# Enforce the access requirement on the Agent Context

An administrator will set **Shared access** or **User identity required** on
each Agent Context. This bounds the [agent creator's choice](0004-agent-context-gateway-and-retrieval-identity.md)
so a second agent or a Playground query cannot bypass a requirement for
end-user access. The same protection extends to the results after retrieval.

## Identity and Gateway

Each workspace will configure trusted identity propagation (TIP) separately
from console sign-in. Reuse a linked sign-in provider when it can establish
a trusted session for the current user, otherwise request workforce authorization.
A local username, self-reported email or Memory actor cannot establish that
session. Support IAM Identity Center first, then IAM federation through the same
interface.

Reuse a compatible Gateway where possible. Preserve the existing Cognito
Gateway's authorizer and project policies. For end-user access, first test
an IAM-authenticated Gateway with an HTTP passthrough target and caller IAM
credentials. The [outbound authorization matrix](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-outbound-auth.html)
excludes caller IAM credentials for ordinary MCP server targets. The
[Context MCP endpoint](https://docs.aws.amazon.com/context/latest/userguide/authentication-and-identity-for-mcp.html)
uses the signing session's identity.

The passthrough path remains unverified. Before enabling it, demonstrate that
the source distinguishes two users with different grants and that a missing
identity cannot yield shared access. If the native path cannot preserve TIP,
evaluate a trusted signing proxy. Never substitute the Gateway role for a user.

## Consequences

- Initially enable end-user access only in authenticated Chat and Playground.
  Reject unsupported calls before invocation, including API keys alone,
  anonymous links, automated evaluations, canaries, calls from other agents
  and channels without trusted user propagation.
- Isolate conversations, history, Memory and retrieval caches by user.
  Restrict access to sensitive traces and retrieved content.
- Default to agentic retrieval. Administrators can restrict schema browsing
  and must explicitly enable additional tools such as search, traversal and
  SQL. [Lake Formation table data grants](https://docs.aws.amazon.com/context/latest/userguide/identity-choosing-iam-vs-idc.html)
  do not hide Glue table and column names returned by search and traversal.
