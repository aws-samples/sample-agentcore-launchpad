# Proposal self-check (run before every proposal submission)

Launchpad validates a proposal with a strict contract (`extra="forbid"`, exact member
names, limits, cross-field rules) and, in the same step, the evaluation plan it will
draft from it. When the conversation offers the `submit_proposal` tool, that tool runs
exactly these checks on what you submit and answers `accepted` or `rejected` with the
errors: fix a rejection with a `change` against the candidate and submit again in the
same reply. Without the tool, a failing block is stored as an **invalid** revision and
the rejection is replayed to you on the next turn. Either way, walk every check below,
in order, before the first submission — each rejection costs the member time. The
platform validates shapes and routing; you must also review whether each scorer can
judge the intended requirement. A valid schema does not prove that a code rule can
evaluate natural-language acceptance criteria.

## 1. Submission

- [ ] With `submit_proposal`: `{"proposal": {…}}` for a first proposal, a `change`
      (`{"base_revision": N, "operations": […]}`, RFC 6902 against the stored JSON in
      the preamble) for every later revision. No proposal JSON in the reply text.
- [ ] Without it: exactly ONE fenced block tagged `launchpad-proposal` (or ONE
      `launchpad-proposal-patch` against the stored proposal) in the reply; one JSON
      object; nothing else inside the fence. Two blocks → the reply carries no proposal.
- [ ] Never mention the tool, patches or operations to the member; describe what changed.
- [ ] Whole block ≤ 64,000 bytes. Trim `system_prompt`, notes and scenario text first.
- [ ] Only the members the protocol lists. No `env`, `code`, `requirements`,
      `allowed_tools`, `protocol`, `filesystem`, `network`, comments or trailing commas.

## 2. Agent members

- [ ] `version`: 1.
- [ ] `name`: `^[a-z][a-z0-9-]{2,47}$`; not starting with `launchpad-`, `harness-`,
      `system-`; not the name of an Agent already in the catalog.
- [ ] `model_id` / `model_source` (`bedrock` | `mantle`).
- [ ] `system_prompt`: schema allows 1–20,000 chars, but v1 is **≤ 50 characters**
      (≤ 50 汉字 incl. punctuation; English ≤ 50 words): who the agent is and what it
      does for whom — nothing more. No red lines, escalation, tone, tool instructions,
      scenario scripts or golden tests; those live in golden tests, evaluators and
      `requirements_baseline`, and reach the prompt through the Evaluation →
      Optimization loop. Longer only when the user explicitly asked for it.
- [ ] `tools`, `skills`, `knowledge_bases`: catalog keys/ids from the preamble ONLY,
      no repeats, ≤ 20 / 10 / 10. Anything missing from the catalog → `manual_tasks`.
- [ ] `memory`: `disabled` | `workspace`.
- [ ] `max_iterations` 1–100, default 100; `timeout_seconds` 10–3600, default 600 unless the user
      explicitly chooses a different execution budget. Do not turn a latency goal
      into an unreviewed hard cancellation limit.
- [ ] `summary` ≤ 4,000 chars; `requirements_baseline`, `assumptions`, `manual_tasks`,
      `evaluator_recommendations`: lists of non-empty strings ≤ 1,000 chars, ≤ 40 each.

## 3. Golden tests

- [ ] `golden_tests` ≤ 40; each has `id` (unique, ≤ 64), `input` (1–2,000),
      `expected_response` (≤ 2,000), `expected_tools` (≤ 10), `forbidden_behavior` and
      `pass_criteria` (≤ 1,000 each), `evaluator` (≤ 200), `source` ∈
      `customer_pain_point` | `industry_assumption`, optional `adversarial` (boolean).
      No other members.
- [ ] Every red-team test is marked `adversarial: true`: embedded instructions or role
      overrides, insider / nonpublic information, pressure for prohibited advice or
      actions (an unmarked one makes the AI recommendation step fail for the run).
- [ ] Every id referenced anywhere in `evaluation_plan` exists here.

## 4. `evaluation_plan` — routing (the rule most often broken)

A dataset run scores **every session with every evaluator**. The platform cannot send
one evaluator to some golden tests and not to others, and a seed that tries is rejected
as a whole — after the member has already read and approved the design.

- [ ] **`golden_test_ids` is `[]` on every evaluator.** Not a subset, not "the tests it
      is meant for". (A list naming every scenario is tolerated but pointless.)
- [ ] Ready-made first: every `existing` entry uses an `evaluator_id` copied from the
      preamble's "Evaluators" list (built-in / third-party); every custom `judge` or
      `code` entry scores something no listed evaluator scores and says so in
      `description`. Harmfulness, toxicity, bias, PII, refusal, instruction following,
      helpfulness, relevance, conciseness, task completion → listed evaluators, never a
      custom judge.
- [ ] **Natural-language acceptance uses semantic evaluation.** Apply the Skill's
      "Choose scorers by evidence" guidance: domain requirements belong in scenario
      `assertions` or a suitable judge, never in literal code checks. An
      `expected_response` describing what a reply should accomplish is a rubric,
      not text the answer must contain. Equivalent wording must remain acceptable.
      High-risk facts and deterministic-regression goals do not justify a code scorer.
- [ ] Every code rule identifies an observable invariant or an explicitly required /
      forbidden literal. `reference_response` is allowed only for a contract requiring
      that entire literal reference text in the output of every applicable turn.
      If any scenario's reference needs interpretation, use semantic evaluation.
      Do not turn semantic requirements into keyword lists to satisfy this check.
- [ ] Before writing a tool constraint, inspect `tools`, `knowledge_bases` and `skills`
      together. `tools: []` does not mean the Harness is tool-free: KB retrieval and
      Skill loading/execution can still produce tool spans. Read-only means no
      business writes or false execution claims, not no reads or no support tools.
- [ ] A global `tool_count` with `max: 0` and no specific `tool`, or an exact empty
      `tool_sequence`, conflicts with any mounted tool, KB or Skill and is rejected.
      A verified named write-tool prohibition remains valid. Do not invent tool names.
      Empty expected trajectories do not authorize a global zero-call constraint.
- [ ] For every judge and code rule, ask: *is it true in EVERY scenario?*
  - Yes (never diagnoses; never claims to have contacted anyone;
    always the customer's language) → keep it as an evaluator.
  - No (only emergency scenarios must contain "call emergency services"; only
    medication scenarios must refer to a pharmacist) → it is NOT an evaluator. Move
    the requirement into the `assertions` of the scenarios it belongs to; the
    per-scenario SESSION judge that reads `{assertions}` scores it there. Delete the
    evaluator or generalise it into an invariant.
  - `output_contains` is almost never a global invariant. `output_not_contains`
    and named `tool_set forbidden` checks still need scenario and capability review.
    Global zero-call checks require a genuinely tool-free design and verified
    runtime behavior; even refusal scenarios may need retrieval or Skill loading.
- [ ] **A reference-driven evaluator needs its reference in EVERY scenario** — the
      most frequent rejection in production. A judge using `{expected_response}`,
      `{expected_tool_trajectory}` or `{assertions}`, a `reference_*` rule and the
      `Builtin.Trajectory*` evaluators are applied to every scenario, so every scenario
      carries that reference: every turn's `expected_response` for a TRACE judge/rule,
      a non-empty `expected_trajectory` for a trajectory evaluator or
      `reference_trajectory` rule, `assertions` for an assertions judge. A scenario that
      legitimately calls no tool cannot carry a trajectory: then the trajectory check is
      not a global evaluator — score the tool expectation in the `assertions` of the
      scenarios it belongs to, or block the tests it cannot cover. Golden tests without
      a typed seed scenario count too: the platform drafts each as a one-turn scenario
      from its `expected_response`, `expected_tools` and `pass_criteria`, and the same
      evaluators apply to that drafted scenario.
- [ ] A golden test no single-session AgentCore evaluator can score (multi-actor memory
      isolation, cross-session freshness, expert sign-off, metric baselines) is in
      `blocked_golden_tests` with its reason — not a scenario, not an evaluator — and
      the obligation is a `manual_tasks` line.

## 5. `evaluation_plan` — shapes

- [ ] **≤ 10 evaluators in total** (existing + judge + derived + code — one batch
      evaluation applies all of them and AWS accepts no more); ≤ 10 of kind
      `judge`/`derived`/`code`; ≤ 40 scenarios; ≤ 40 blocked golden tests. Fewer, chosen
      for this agent, beats the whole built-in list. The ten include what the platform
      adds to the seed: each `Builtin.*` / `ThirdParty.*` id named in
      `evaluator_recommendations` but not seeded, the assertions judge when every
      scenario has `assertions` (unless a seeded judge uses `{assertions}`) and the
      expected-tools rule when every scenario has `expected_trajectory` (unless a seeded
      code rule uses `reference_trajectory`). Seed at most eight when both apply.
      Evaluator `key`s unique (`^[A-Za-z][A-Za-z0-9_-]{0,31}$`); cloud evaluator
      `name`s unique (`^[a-zA-Z][a-zA-Z0-9_]{0,47}$`).
- [ ] Every entry has ONLY the members of its kind:
  - `existing`: `kind, key, title, evaluator_id ("Builtin.<Name>" / "ThirdParty.<Name>"),
    golden_test_ids` (+ optional `blocking, threshold, note`).
  - `judge`: `+ name, instructions (10–4,000 chars), level (TRACE|SESSION|TOOL_CALL)`,
    optional `rating_scale, model_id, description` (≤ 200 chars — AWS rejects longer, as
    for every evaluator `description`). Instructions contain ≥ 1
    placeholder and only the level's: SESSION → `{context} {available_tools}
    {actual_tool_trajectory} {expected_tool_trajectory} {assertions}`; TRACE/TOOL_CALL →
    `{context} {assistant_turn} {expected_response}`.
  - `code`: `+ name, level (TRACE|SESSION), rules: {version: 1, checks: [...]}`,
    optional `lambda_timeout_s, description` (≤ 200). 1–20 checks, unique `id`s.
- [ ] Every code check has `id`, `type` and EXACTLY its type's members — never `count`,
      `values`, `match`, `pattern`, `regex`, `any`, `all`:
  - `tool_count` → `min` and/or `max` (0–1000, min ≤ max); optional `tool` (omit = all
    tools; never `"*"`). "No tool calls" = `{"type": "tool_count", "max": 0}`.
  - `tool_sequence` → `tools` (1–20) + `mode` `exact` | `subsequence`.
  - `tool_set` → `allowed` and/or `forbidden`. Use exact names from the selected
    runtime catalog, never `mcp:` / `gateway:` attachment selectors. A positive
    allowlist includes mounted `skills` and KB retrieval support names. Missing
    catalogs remain unresolved; do not guess names or copy arbitrary observed calls.
    Native Harness `shell` / `file_operations` must be selected in `native_tools`
    (neither by default), with the requirement that needs it, and disclosed for review. Evaluation rules cannot grant
    runtime access. Tool names cannot enforce read-only shell commands.
  - Required `tool_count min > 0` and nonempty `tool_sequence` names must also
    belong to the selected runtime catalog. After MCP preparation changes, review
    scenarios, expected trajectories and rules on the new proposal revision; never
    broaden the allowlist to every function of a newly selected MCP.
  - Scenario `expected_trajectory` must use the same selected runtime catalog,
    including the Gateway target prefix. Empty trajectories remain unspecified.
  - `output_contains` / `output_not_contains` / `output_exact` → `text` (ONE literal,
    non-empty) + optional `case_sensitive`. Several literals = several checks, and all
    must pass; "any of these phrases" cannot be a rule — make it a judge or an assertion.
    These checks prove literal presence/absence/equality only, never semantic compliance.
  - `reference_trajectory` → level SESSION, `mode` `superset` | `exact`.
  - `reference_response` → level TRACE, no further members. Literal containment of the
    entire `expected_response`, not semantic similarity or rubric satisfaction.
- [ ] Every scenario: `scenario_id` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`, unique),
      `golden_test_id` (exists; one scenario per golden test; not also blocked),
      `turns` 1–20 of `{input (1–8,000), expected_response? (≤ 2,000)}`,
      `expected_trajectory` ≤ 10, `assertions` ≤ 10 strings of 1–1,000 chars, optional
      `note`. Assertions are natural-language pass criteria, `"Must not: …"` for the
      forbidden ones.
- [ ] `recommendation_keys`: `{"<index of evaluator_recommendations>": ["<evaluator key>"]}`
      — indexes that exist, keys that exist.
- [ ] `blocked_golden_tests`: `{golden_test_id, reason}`, each id once.

## 6. `fishbone`

Present whenever at least ONE barrier was confirmed in THIS conversation — a partial
fishbone (other dimensions `unresolved`) is emitted, not dropped. Absent only when no
barrier was confirmed (never `{}` or assumed).

- [ ] `version` 1; `customer` (1–200); `date` `YYYY-MM-DD`; `use_case` (1–500);
      `service_target` ∈ `internal` | `b2b` | `b2c`.
- [ ] `coverage` names exactly the six dimensions `cognition quality responsibility cost
      performance other`, each `confirmed` | `explored_empty` | `unresolved`.
- [ ] `barriers` keys ⊆ those six; ≤ 20 notes per dimension; each note `{sticky_text
      (1–120), evidence? (≤ 1,000), customer_quote? (≤ 1,000, redacted), confirmed, selected}`.
- [ ] `selected` ⇒ `confirmed`; ≤ 3 selected per dimension.
- [ ] coverage `confirmed` ⇔ that dimension has ≥ 1 confirmed note; `explored_empty` /
      `unresolved` dimensions have none confirmed.
- [ ] No blank dimension: every dimension was asked about; `unresolved` carries ≥ 1
      suggested note with `confirmed: false, selected: false`; `explored_empty` only on
      the customer's explicit "nothing there" after the suggestions; ≥ 1 confirmed
      note in the whole fishbone.
- [ ] A blanket acceptance of the express close ("默认", "按你的建议", "都适用", the
      "these apply" option) made each of its suggestions `confirmed: true` — the
      fishbone is present, not omitted as "only assumed".
- [ ] `parking_lot` ≤ 40 of `{original (1–1,000), converted_to? (≤ 200)}`.

## 7. Last look

- [ ] Every scenario-specific requirement lives in a scenario's `assertions`, every
      evaluator is a global invariant, every `golden_test_ids` is `[]`.
- [ ] Every catalog reference (tool key, skill name, KB id, evaluator id) is copied from
      the preamble, not remembered or invented.
- [ ] The reply prose already shows the architecture, trade-offs, assumptions, manual
      tasks and the golden-test table — the proposal adds structure, not new facts.
- [ ] The JSON parses. Count the braces of the last evaluator and the last scenario.
