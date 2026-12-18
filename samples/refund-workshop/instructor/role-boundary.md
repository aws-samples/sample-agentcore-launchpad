# Permissions boundary for the lab's agent role

Launchpad creates one execution role per lab agent, named
`launchpad-agent-rw90-<12 hex>-agent-<agent id prefix>`. By default the role has no
permissions boundary, and Launchpad refuses a role that has one.

## Configuration

Set `agent_role_boundary_arn` in the `refund_workshop` binding to the ARN of an IAM
managed policy:

- `config/launchpad.yaml`: `refund_workshop: {..., agent_role_boundary_arn: <arn>}`
- environment: the same key inside the `LAUNCHPAD_REFUND_WORKSHOP` JSON
- `instructor/serve.py`: the `refund_workshop` object in `<prefix>.bindings.json`.
  `lab.py` does not write this key; add it to the file before you start `serve.py`.

Use it when the account requires every role that Launchpad's host role creates to carry
a fixed boundary, for example an account whose other `launchpad-*` roles all carry the
same boundary policy.

The value must be `arn:aws:iam::<lab account>:policy/<optional path/><name>` or an AWS
managed policy `arn:aws:iam::aws:policy/...`. Any other value stops save, deploy and
provision with `agent.workshop_mismatch` (the message names
`agent_role_boundary_arn`) before any IAM write.

When the key is set:

- a new role is created with the boundary;
- an existing role without a boundary gets it (`PutRolePermissionsBoundary`);
- an existing role with a different boundary is refused and left unchanged;
- every Runtime create or update re-reads the role and requires exactly this boundary.

When the key is unset or empty, nothing changes: a role with any boundary is refused.

The host role needs `iam:PutRolePermissionsBoundary` on the agent roles in addition to
its existing IAM grants. If its `iam:CreateRole` grant has an `iam:PermissionsBoundary`
condition, that condition must match this ARN.

## What the boundary must allow

The role can only do what both its inline policy and the boundary allow. The inline
policy is the role's only policy: `verify_workshop_role` requires no attached managed
policies. The boundary must allow at least the statements below, which are the whole
inline policy (`agent_iam.policy_document`, narrowed by `refund_workshop.narrow`).
`<account>` is the lab account, `<region>` is the lab Region (`us-east-1` or `us-west-2`), `<prefix>` is
`rw90-<12 hex>`, and `<runtime base>` is `<prefix>` with `-` replaced by `_`, followed
by `_agent`.

| Sid | Actions | Resources | Condition |
|---|---|---|---|
| `BedrockModels` | `bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream` | `arn:aws:bedrock:*::foundation-model/amazon.nova-2-lite-v1:0`, `arn:aws:bedrock:<region>:<account>:inference-profile/global.amazon.nova-2-lite-v1:0` | none |
| `AgentContextRead` | `context:AgenticRetrieveStream`, `context:SearchAgentContext`, `context:TraverseAgentContext`, `context:ExecuteSql` | `arn:aws:context:<region>:<account>:agent-context/<agent context id>` | none |
| `AgentContextMcp` | `context-mcp:InvokeMcp` | `*` | `StringEquals aws:RequestedRegion = <region>` |
| `AgentContextKb` | `bedrock:Retrieve`, `bedrock:GetDocumentContent` | `arn:aws:bedrock:<region>:<account>:knowledge-base/<knowledge base id>` | none |
| `Telemetry` | `logs:CreateLogGroup`, `logs:CreateLogStream`, `logs:PutLogEvents`, `logs:DescribeLogStreams` | `arn:aws:logs:<region>:<account>:log-group:/aws/bedrock-agentcore/runtimes/<runtime base>_??????-*` and the same with `:log-stream:*` | none |
| `WorkshopRefund` | `bedrock-agentcore:GetGateway`, `bedrock-agentcore:InvokeGateway` | `arn:aws:bedrock-agentcore:<region>:<account>:gateway/<prefix>-refund-<10 chars>` | none |

The learner creates the Agent Context during class, so a boundary written in advance
needs `agent-context/*` (or a matching pattern) for `AgentContextRead`.

The role has no S3, X-Ray, CloudWatch metrics, workload identity, Memory, ECR or
Secrets Manager grant, so the boundary needs none of them. The `check_private_sample`
tool expects its S3 read of the control object to be denied. The inline policy already
denies it, so a boundary that allows or denies S3 does not change that result.

The trust policy (`bedrock-agentcore.amazonaws.com`, `aws:SourceAccount` = the lab
account) is not affected by a boundary.
