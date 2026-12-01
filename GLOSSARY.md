# AgentCore Launchpad

One console over the real Amazon Bedrock AgentCore services: an agent is created,
deployed, invoked and observed through a single control plane.

## Runtime platform

**Platform version**:
The AgentCore Runtime generation an agent runs on — V1, or V2 (snapshot-started
microVMs). Distinct from a runtime *version*, which is one immutable configuration
snapshot of a runtime.
_Avoid_: runtime version (for this meaning), V2 runtime

**CPU architecture**:
The instruction set an agent's runtime executes — ARM64 (the default) or X86_64 (V2
only). Fixed when the runtime is created; an agent never changes it.
_Avoid_: architecture (unqualified — it already names the architecture doc and the
Architect assistant), arch, platform

## File system mounts

**VPC mount**:
An S3 Files or EFS access point mounted through the file system's mount targets, from
an agent placed in a VPC by a network profile.
_Avoid_: BYO mount (when the route matters), private mount

**Endpoint mount**:
An S3 Files or EFS access point mounted through the service's regional endpoint, from
a PUBLIC agent on platform version V2 — no subnets, security groups or mount targets.
_Avoid_: PUBLIC mount, public file system, internet mount
