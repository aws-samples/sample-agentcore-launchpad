# Each project has its own image repository

Agents that are built from an image share one ECR repository, `launchpad-agents`, across the
projects of a workspace. An agent's code runs with its execution role, and that role can pull
from the repository, so it can pull every project's image: code, prompts and packaged Skills.
Deploying only a project's own images (`services/agent_images.py`) does not change that.

Each project gets `launchpad-agents/<project>`, and each of the platform's runtimes that runs
other people's code gets `launchpad-agents/platform/<runtime>`. A role is granted the
repository of the version being deployed, of the versions its endpoints serve and of the one a
rollback goes to next, nothing else.
A workspace is switched over by an operator, step by step
(`backend/scripts/scope_agent_images.py`); isolated projects already had such a repository.

## What AWS says

- **The execution role pulls.** AgentCore assumes it "to pull the image from Amazon ECR"
  ([MCP servers in Runtime](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-mcp.html)),
  and the documented role policy has the statement `ECRImageAccess`
  ([execution role](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-permissions.html#runtime-permissions-execution-role)).
  There is no setting for another role or for the service's own.
- **The least it needs** is `ecr:BatchGetImage` and `ecr:GetDownloadUrlForLayer` on the
  repository, and `ecr:GetAuthorizationToken`, which takes no resource (same page).
- **ECR cannot limit a pull to a tag.** The only resource of these actions is the repository,
  and the only condition keys are the repository's own resource tags
  ([service authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticcontainerregistry.html)).
- **The permission cannot be taken back after a deploy.** Platform version V1 "initializes new
  instances from your container image" when its pool is empty, and V2 prepares a snapshot
  whenever an endpoint points to a version
  ([platform versions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-how-it-works.html#runtime-platform-versions)).
  AWS does not say that nothing else pulls.

## Considered options

| | Security | Change | Existing images | Cost | Going back |
|---|---|---|---|---|---|
| **A repository per project** (chosen) | A role reads its project's images. The project is the boundary everywhere else too | Small: isolated projects have it, CodeBuild may push to `launchpad-agents/*` | Move with the next deploy | Base layers once more per project | Switch off, deploy again |
| A repository per agent | A role reads its own images only | A repository to make and delete with each agent; the workspace roles may not delete one | Same | Base layers once more per agent | Same |
| Prefixes or tags inside one repository | None: IAM does not see them | – | – | – | – |
| Pull permission only while deploying | Closes it between deploys, and breaks V1 starts and new endpoints | Small | Stay | None | Easy |
| Pull only without a session (`Null` on `aws:AgentCoreRuntimeSourceSid`) | Weak: code that runs at import has credentials without the key, by AWS's own [description](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html#runtime-session-isolation), and AWS does not say how the pull itself is marked | Small, V2 only | Stay | None | Easy |

## Consequences

- Agents of one project can still read each other's images.
- The shared repository stays readable for a role until none of its endpoints serves a version
  from there and the last release cannot be taken back to one. A `live` endpoint keeps it until
  the release is signed, a rollback target until the release after that. Going back further
  opens the role, and the boundary of an isolated project, before the endpoint moves.
- The script that narrows the Skill Lab worker ([ADR-0006](0006-skill-lab-sandboxes-are-scoped-by-session-id.md))
  and this one write the same role. Each changes only its part: this one the repositories, that
  one takes them from the resource map, also when it puts a saved policy back.
- An agent on the shared execution role is not covered; `migrate_agent_roles.py` comes first.
- An image that is brought from the shared repository is copied into the project's. Otherwise
  naming one's own old image would be a way to be granted the whole repository.
- The build role still reads and writes every repository. Only the platform's recipe uses it:
  a member's Dockerfile is built before the login (`deployer/byoc_buildspec.yml`).
