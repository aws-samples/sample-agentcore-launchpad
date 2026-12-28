# Skill Lab sandboxes are scoped by their session id

A Skill Lab task runs the Skill's own code in an AgentCore Runtime microVM, where any
code can use the worker role. One role serves every job of a workspace, so it must not
reach another job's files. Each session is limited by the role policy itself: a task's
files live under its session id, and the role is granted only
`skill-lab/exec-jobs/${aws:AgentCoreRuntimeSourceSid}/*`. AgentCore sets that key in the
credentials of a session on platform version V2
([session context keys](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html#runtime-session-isolation)).

## Consequences

- The backend can be upgraded alone: files under a session id work with the old role and
  with every worker image. The role comes last, and going back starts with the role.
- The worker runtime must be on V2. On V1 the key is missing and the policy grants no S3
  at all, so an existing role is narrowed only by an operator, with a script that moves
  the runtime, checks both directions with a real session and undoes a failed change.
- The credentials a sandbox could copy out stay valid until they expire, for its own
  task's files, any Bedrock model, the worker's log groups and image pulls
  ([ADR-0007](0007-one-image-repository-per-project.md) limits these to the worker's own image). A job reads
  its result once, so changing those files later has no effect.
- The session id is an address as well: whoever may invoke the worker and names a running
  session gets into its sandbox. Agent roles that may invoke every runtime therefore have a
  Deny on the worker, and the worker role may not list log streams, which have the ids in
  their names. Pinning each session to a user id (V2) would close it for every caller, but
  the backend would need `InvokeAgentRuntimeForUser` on the worker.
- A change to where the runner puts its files must keep the session id as the first
  segment after `skill-lab/exec-jobs/`.

## Considered options

- **Temporary credentials per task from an STS session policy.** The backend itself runs
  on role credentials, so role chaining limits them to one hour, less than a task may
  take. They would need refreshing, a new trust policy and new worker code, and would
  add a secret to the request.
- **Presigned URLs, no S3 on the role** (what the coding runtime does). Slightly stronger,
  because a sandbox keeps no S3 access. But a URL ends with the credentials that signed
  it, which can be within minutes on an instance role, so the upload URL has to be made
  when the task is done. That needs a new exchange between the backend and the worker, a
  rebuilt image before anything works, a fallback for older images, and care that URLs
  stay out of logs. It is the way to go if a platform without session context keys must
  be supported.
