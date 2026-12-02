# Delegation discovery is project-scoped, card metadata is a hint, and it fails closed

A delegating agent searches the Registry from inside its runtime
(`SearchDiscoverableRegistryRecords`), where no viewer identity exists. The console's
per-member visibility rules (`_hidden_record_ids`) therefore cannot apply there. We do
not route discovery back through a platform API to enforce them, because that would add
a runtime → platform dependency. Instead, an APPROVED Agent card counts as published to
its project, or to the workspace if it is outside any isolated project. Discovery keeps
only cards in the delegating agent's own project (or in no isolated project), which
matches the isolated-project permissions boundary that would refuse cross-project calls
anyway. Member-level visibility is not enforced.

The card a search returns can be stale: an update leaves the previously approved
revision discoverable until the new one is approved, and moving an agent onto its `live`
endpoint does not touch its card. So card metadata is never a security control. The
production qualifier is not read from the card. The delegating runtime calls `live`
first and falls back to DEFAULT only when that endpoint does not exist, and it never
caches the fallback (a cached DEFAULT would outlive a later move to `live` and bypass
the Agent-DLC gate). Inbound mode and runtime-user hints in the metadata only filter
or shape the call; if one is stale, the call fails, it does not escalate.

One field is required: `launchpad.agent_id`, which never changes. The delegating agent
uses it to exclude itself and to scope the Specialist's memory actor
(`<specialist>__<human>`, not the caller's `<caller>__<human>`). A card without it fails
closed and is never offered to the model. Existing cards gain it through an
admin-triggered, status-preserving backfill across all workspaces, never on startup.

## Consequences

- A member who hides an agent from other members has not hidden it from Delegation.
  Not approving (or REJECTing) its Registry record is the control.
- Calling a Specialist without a `live` endpoint costs one extra failed invoke per call.
- The shared call core also fixes Agent tools: their Specialists now remember under
  their own scope. Memory written under the caller's scope before is not migrated.
- Specialist calls go runtime to runtime, outside the platform's invoke entrance, so
  they count against no person's monthly budget; their cost is attributed to each
  Specialist agent's own cost tags, the same as for Agent tools.
- The authenticated user travels as `launchpad_user` in the payload and becomes a
  Specialist's `runtimeUserId`. Only the platform sets it, for console users. But code
  running inside a delegating runtime (e.g. an approved SB-3 custom tool executed in the
  runtime) holds the role's `InvokeAgentRuntimeForUser` grant and could forge it; with
  an empty allow-list that grant covers every runtime of the account. Approving a custom
  tool on a delegating agent is therefore trusting it with any user's runtime identity.
