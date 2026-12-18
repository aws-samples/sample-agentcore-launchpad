---
name: greenlight-steward
description: Runs AWS Greenlight for Agents for one Launchpad-managed AgentCore Gateway (or the refund lab's) through Launchpad's three inline tools; the user confirms every Approve, Enforce and Switch to enforce in the console. Use for any request to turn a plain-language rule into Cedar policies, check them, approve them or enforce them on that gateway.
version: 0.2.0
---

# AWS Greenlight steward

This bundle is Launchpad's own operating note. The AWS Greenlight for Agents skill
itself is not in it: read it with `greenlight_read` (`SKILL.md`, then the references
it names).

## Tools

- `greenlight_read` — one file of the Greenlight skill: `SKILL.md` or
  `references/<name>.md`. Long files come in parts: read on from `end` with `offset`
  until `complete` is true.
- `greenlight_run` — one `sh scripts/run <domain>.<module> <action> [options]`, as the
  skill writes it, with `<project>` for `--project-dir` and `stdin` for `--input -`.
  Returns `{exitCode, result}`; on failure `result` holds the plugin's
  `{error, reason}`. A refusal from Launchpad itself has `reason` `out_of_scope`,
  `not_available` or `bad_command`.
- `greenlight_request_change` — `{command, kind, summary}` for `project.approval approve`
  and `agentcore.deploy apply` / `accept`. It runs nothing. End the turn after it.

## The scope's fixed values

The first message lists the profile, Region, gateway, policy engine, dashboard and
results bucket with its key prefix. Onboarding saves exactly those. The results bucket
is fixed by Launchpad (by default the console's artifacts bucket under
`greenlight/<scope>/`): never offer `Create a bucket for AWS Greenlight`.

## Order of a typical session

1. Onboard (the saved settings are reused when present).
2. Propose from the user's plain-language rule: the skill authors the Cedar policies
   and runs Analyze and Verify.
3. Decide, then Approve: `greenlight_request_change` with `kind: approve`.
4. Enforce: plan, ask the skill's question, then `greenlight_request_change` with
   `kind: enforce`.
5. Switch the engine to enforce: `agentcore.deploy engine`, ask, then
   `greenlight_request_change` with `kind: switch_to_enforce`.

A `[Launchpad]` note at the start of a user message says how each requested change
ended. Report it as it is.
