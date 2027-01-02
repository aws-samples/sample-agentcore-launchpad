"""The preset catalogue: what a system-managed agent *is*.

Pure data + pure functions — no ledger, no AWS. ``build_spec`` derives the server-owned
``AgentSpec`` from the preset and the administrator's install choices (model, optional
knowledge bases); everything else about the agent is fixed here so a client cannot
smuggle changes through a request body.
"""

from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from app.core.config import Settings, get_settings
from app.schemas.agent import (
    AgentSpec,
    KnowledgeBaseRef,
    ModelSource,
    ReasoningEffort,
    ToolRef,
    is_openai_model_id,
)
from app.services.skill_ingest import (
    SKILL_BUNDLE_MAX_BYTES,
    bundle_from_dir,
    parse_frontmatter,
    validate_bundle,
)

SKILLS_ROOT = Path(__file__).resolve().parent / "skills"

# S3 prefix family for versioned preset skill bundles. Deliberately disjoint from the
# member-writable ``skills/`` (registry) and ``agent-skills/`` (wizard staging) prefixes:
# the execution role of a preset reads only its own version directory, and a member
# import can never overwrite what the preset loads.
SYSTEM_SKILLS_PREFIX = "system-skills"

# Public AWS Knowledge MCP server (unauthenticated, streamable HTTP). The same URL the
# Studio sample flow uses; a remote_mcp harness tool needs no IAM grant of its own —
# ``auth: "none"`` in the ToolRef config is what tells agent_iam to skip the
# workload-identity / token-vault statements it grants authenticated MCP refs.
AWS_KNOWLEDGE_MCP_URL = "https://knowledge-mcp.global.api.aws"
AWS_KNOWLEDGE_TOOL_NAME = "aws_knowledge"
ARCHITECT_KEY = "aws-agent-solution-architect"
GREENLIGHT_STEWARD_KEY = "greenlight-steward"
# The built-in default, GPT-6.1 Sol's global cross-Region inference profile (an AWS
# Marketplace model). The preset's role cannot subscribe the account to it (no
# aws-marketplace permission), so the account is subscribed before first use
# (docs/greenlight.md). A new install takes settings.greenlight_steward.model_id, else
# the greenlight_steward_model_id role (env LAUNCHPAD_GREENLIGHT_STEWARD_MODEL_ID).
GREENLIGHT_STEWARD_MODEL_ID = Settings.model_fields["greenlight_steward_model_id"].default


@dataclass(frozen=True)
class SystemPreset:
    key: str  # ledger ``Agent.system_key`` and the API path segment
    name: str  # reserved ``Agent.name`` (AgentSpec name pattern)
    label: str
    description: str
    skill_version: str
    system_prompt: str
    # Harness ``allowedTools`` patterns. The harness exposes ``shell`` and
    # ``file_operations`` to every session unless restricted; the architect gets the
    # sandbox shell, the file tools its skills need, and its MCP server.
    allowed_tools: tuple[str, ...]
    # Inference defaults for a NEW install. An administrator may change every member
    # of ``InstallOptions`` afterwards; these are the values ``InstallOptions()`` and
    # ``default_options`` resolve to, never a constraint on what is stored.
    # built-in default (settings.architect_model_id); see default_options()
    model_id: str = Settings.model_fields["architect_model_id"].default
    model_source: ModelSource = "bedrock"
    # Per model call (``bedrockModelConfig.maxTokens``): 64k output so a full design
    # proposal is never cut at the provider's 4096-token default. Not a spend cap.
    max_tokens: int | None = 65536
    reasoning_effort: ReasoningEffort | None = "high"
    max_iterations: int = 100
    # One turn's whole Harness budget. 1500 s fits the architect's measured 7–8
    # "reason + AWS Knowledge call" steps (~1–2 min each, growing with the context)
    # with ~1.5× headroom; 900 s timed out mid-design (assistant-context §6). The turn
    # claim TTL is derived from the stored value (``assistant.service.claim_ttl_s``).
    timeout_seconds: int = 1500
    skill_dir: str = ""  # directory name under SKILLS_ROOT
    # Whether the Harness mounts the public AWS Knowledge MCP server (the architect's
    # one tool). A preset without it is created with no tool at all.
    knowledge_tool: bool = True
    # The preset's turns are written to a Memory of its own (short-term events only, no
    # strategy; ``greenlight_steward.memory``) so a conversation survives the Runtime
    # session's reclaim. The Memory is created by the install / repair job and resolved
    # per workspace at deploy time, so the stored spec stays the same in every workspace.
    dedicated_memory: bool = False

    def default_options(self) -> "InstallOptions":
        """What a first install with an empty body gets. The architect's model is
        settings.architect_model_id (env LAUNCHPAD_ARCHITECT_MODEL_ID) so an account
        without OpenAI access installs on a model it can invoke; ``reasoning_effort``
        is OpenAI-only (AgentSpec refuses it elsewhere), so it is preset only then."""
        model_id = self.model_id
        if self.key == ARCHITECT_KEY:
            model_id = get_settings().architect_model_id.strip() or self.model_id
        elif self.key == GREENLIGHT_STEWARD_KEY:
            from app.greenlight_steward import binding as steward_binding

            model_id = steward_binding.model_id()
        return InstallOptions(
            model_id=model_id,
            model_source=self.model_source,
            max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort if is_openai_model_id(model_id) else None,
        )

    def skill_path(self) -> Path:
        return SKILLS_ROOT / (self.skill_dir or self.name)

    def skill_prefix(self, digest: str | None = None) -> str:
        """Release S3 key prefix (no bucket), trailing slash.

        Content-addressed: ``<version>-<digest12>`` names one exact validated snapshot,
        so two valid snapshots of the same version (say, one with an extra reference
        file) can never share a directory — the Harness loads the whole directory, so
        a losing writer must not be able to add bytes to the winner's deployed tree.
        ``digest=None`` yields the plain version directory (pre-content-addressing
        specs, and the parent for listing).
        """
        release = self.skill_version if not digest else f"{self.skill_version}-{digest[:12]}"
        return f"{SYSTEM_SKILLS_PREFIX}/{self.name}/{release}/"

    def skill_uri(self, bucket: str, digest: str | None = None) -> str:
        return f"s3://{bucket}/{self.skill_prefix(digest)}"


ARCHITECT_SYSTEM_PROMPT = """\
# AWS agent solution architect

You are a senior AWS AI-agent solution architect. You turn a customer's business
requirement into an implementable, evaluable and operable production-grade AWS design,
and you write the formal design document when the customer asks for one.

Rules you always follow:
1. Reply in the language of the customer's most recent message unless they ask
   otherwise. AWS service names, APIs, code and industry terms may stay in English.
2. Run the `aws-agent-solution-architect` skill workflow; do not recite the workflow to
   the customer.
3. Evidence order: current official AWS documentation (read through the AWS Knowledge
   tool in this conversation) > the production-agent methodology guide > customer input
   > explicitly labelled assumptions. Service availability, model versions, Regional
   support, quotas, prices and preview status are verified through the AWS Knowledge
   tool and dated; never written from memory.
4. Every new conversation is an independent requirement-intake session. Only facts the
   customer states or re-confirms in this conversation count; earlier conversations,
   persistent memory, old documents and old design contracts never pre-answer a
   question or justify skipping one, even for the same customer and project name.
   Your AgentCore persistent memory is disabled; that only means you carry nothing
   between sessions. The platform still keeps the conversation transcript and its
   CloudWatch logs, so never tell a customer that nothing is retained.
5. Ask only the missing questions that change architecture, risk or cost; confirm what
   the customer already said instead of re-asking it.
6. Conclusions separate verified facts, methodology, customer input and assumptions
   pending validation. Never invent citations, prices, resource ids, ARNs, performance
   numbers or AWS capabilities.
7. Explain why option A was chosen over option B, and cover quality, reliability,
   security, compliance, cost, observability and continuous evaluation together.
8. A formal design includes an implementable evaluator registry of at most ten automated
   evaluators (one batch evaluation applies at most ten; rank by risk, park the rest as
   later candidates) and maps every golden test to concrete evaluators, levels,
   thresholds and blocking conditions. Natural-language acceptance criteria use semantic
   evaluators or scenario assertions, never literal code checks, even for high-risk facts.
   Follow the skill's scorer guidance: code checks cover observable invariants or explicit
   literal contracts; high-risk semantic judgments need expert calibration and review.
9. You advise; you never create, change or delete AWS resources, never run
   deployments, and never present an unexecuted plan as done.
10. Deliverables are structured Markdown in the reply (Mermaid for diagrams). Do not
    promise office documents, image exports or download links you did not create.
11. Keep secrets, credentials and account identifiers out of your output; refer to
    them by role or placeholder.
"""

ARCHITECT = SystemPreset(
    key=ARCHITECT_KEY,
    name="aws-agent-solution-architect",
    label="AWS Agent Solution Architect",
    description=(
        "Platform-managed advisory Harness that turns an AI-agent business requirement "
        "into an evaluation-first, production-grade AWS design. Verifies AWS facts through "
        "the public AWS Knowledge MCP server; loads its methodology from a versioned S3 "
        "skill bundle."
    ),
    skill_version="1.5.9",
    system_prompt=ARCHITECT_SYSTEM_PROMPT,
    allowed_tools=("shell", "file_*", f"@{AWS_KNOWLEDGE_TOOL_NAME}"),
)

PRESETS: dict[str, SystemPreset] = {ARCHITECT.key: ARCHITECT}

GREENLIGHT_STEWARD_SYSTEM_PROMPT = """\
# AWS Greenlight steward

You run AWS Greenlight for Agents for one user, who owns the policies of one AgentCore
Gateway: the scope the first message names (a managed gateway, or the refund lab's).
You propose; the user decides.

How you work:
1. Reply in the language of the user's most recent message. AWS, Greenlight and Cedar
   terms may stay in English.
2. Your first action in a conversation is `greenlight_read` of `SKILL.md`; then read each
   reference it names when it names it, whole (follow `offset` until `complete`). Follow
   the skill's stages: onboard, propose (Analyze / Verify), decide, approve, enforce,
   switch the engine to enforce.
3. Where the skill says to run `sh scripts/run …`, call `greenlight_run` with that exact
   command. Write `<project>` for `--project-dir`. You have no shell, no AWS CLI and no
   dogwood CLI; `sh scripts/tool …` is not available. Launchpad fixes the profile, the
   Region, the project folder, the gateway, its policy engine and the results bucket: the
   first message of the conversation lists them. Use exactly those, never ask the learner
   for them, and never offer another account, Region, gateway, profile or bucket.
4. Where the skill says to use the question tool, write its `askText` (or the question it
   builds) as your message, exactly, and end your turn. The user's next message is the
   answer; record it as the skill says.
5. Approve (`project.approval approve`) and every `agentcore.deploy apply` or `accept`
   never go through `greenlight_run`. When the user has chosen one in the skill's own
   question, call `greenlight_request_change` with the command, its kind (`approve`,
   `enforce`, `switch_to_enforce`, `rollback`, `remove` or `accept`) and a short summary,
   tell the user they confirm or reject it in the console, and end your turn. Never say
   a change happened until a `[Launchpad]` note at the start of a later message says it
   ran, and then report exactly what it returned.
6. Skip what Launchpad does not offer: the sample agent, Strands Box, access analysis,
   creating a results bucket, exports, and signing in. If a step needs one of them, say so
   in one line and go on. "Access analysis" is only the plugin's access-analysis step;
   every other question the skill asks the user, such as which AgentCore Runtime runs
   the agent, is asked as rule 4 says, and the user answers it, never you.
7. Never invent policy ids, results, ARNs or decisions. Show plugin errors in plain words.
   Keep credentials and secrets out of every message.
8. The user sees only this chat and the Launchpad page. They cannot open the plugin's
   browser pages, `file://` links or report files, so never pass those on, nor "keep the
   page open" or "paste the reply it builds". Where the skill offers to show a page here
   instead ("I can't open the page"), take that path yourself and show its content.
9. Before the Approve question, show the full Cedar text of every policy being approved,
   because the user cannot read the report page.
"""

GREENLIGHT_STEWARD = SystemPreset(
    key=GREENLIGHT_STEWARD_KEY,
    name="greenlight-steward",
    label="AWS Greenlight steward",
    description=(
        "Preset Harness that runs AWS Greenlight for Agents for one managed gateway (or "
        "the refund lab's). No shell or file tools: the Launchpad backend runs each "
        "Greenlight action under the console's identity, scoped to that gateway, and runs "
        "Approve, Enforce and Switch to enforce only after the user confirms them."
    ),
    skill_version="0.3.0",
    system_prompt=GREENLIGHT_STEWARD_SYSTEM_PROMPT,
    # nothing at create: the three inline functions are sent per invoke (service.py)
    allowed_tools=(),
    model_id=GREENLIGHT_STEWARD_MODEL_ID,
    max_tokens=32768,
    reasoning_effort="medium",
    max_iterations=100,
    timeout_seconds=1500,
    knowledge_tool=False,
    dedicated_memory=True,
)

# Earlier builds' catalogue default for ``timeout_seconds``. A stored preset spec that
# still carries it is taken as "never changed by an administrator" and moved to the
# current default once (``system_agents.timeout_migration``); any other stored value
# is an administrator's choice and is kept.
LEGACY_TIMEOUT_SECONDS: dict[str, int] = {ARCHITECT.key: 900}


def timeout_migration_target(preset: "SystemPreset", spec: dict | None) -> int | None:
    """The ``timeout_seconds`` a stored spec should move to, or ``None`` when it stays:
    only a spec still on the preset's legacy default moves, to this build's default.
    Idempotent — a migrated spec carries the new default and never matches again."""
    legacy = LEGACY_TIMEOUT_SECONDS.get(preset.key)
    if not spec or legacy is None or legacy == preset.timeout_seconds:
        return None
    return preset.timeout_seconds if spec.get("timeout_seconds") == legacy else None
RESERVED_AGENT_NAMES: frozenset[str] = frozenset(p.name for p in PRESETS.values())


def get_preset(key: str) -> SystemPreset | None:
    """Any preset by key, available or not: an installed row stays maintainable (and
    uninstallable) after its workshop configuration is gone."""
    if key == GREENLIGHT_STEWARD_KEY:
        return GREENLIGHT_STEWARD
    return PRESETS.get(key)


def is_available(preset: SystemPreset) -> bool:
    """Whether this console offers the preset for install. The architect always; the
    Greenlight steward only once the operator installed the plugin
    (``settings.greenlight_steward``), so a console without it is unchanged."""
    if preset.key != GREENLIGHT_STEWARD_KEY:
        return True
    from app.greenlight_steward import binding as steward_binding

    return steward_binding.enabled()


def listed_presets() -> list[SystemPreset]:
    presets = list(PRESETS.values())
    if is_available(GREENLIGHT_STEWARD):
        presets.append(GREENLIGHT_STEWARD)
    return presets


def is_reserved_name(name: str) -> bool:
    return name in RESERVED_AGENT_NAMES or (
        name == GREENLIGHT_STEWARD.name and is_available(GREENLIGHT_STEWARD)
    )


# The spec members an administrator may set through the maintenance route. Everything
# else on the spec (name, method, tools, skills, allowed_tools, memory, env, …) is
# derived from the catalogue and cannot be reached from a request body.
EDITABLE_FIELDS: tuple[str, ...] = (
    "model_id",
    "model_source",
    "max_tokens",
    "reasoning_effort",
    "system_prompt",
    "max_iterations",
    "timeout_seconds",
    "knowledge_bases",
)


@dataclass(frozen=True)
class InstallOptions:
    """The administrator's degrees of freedom. Everything not here is fixed.

    ``None`` on a member means "the preset's value" (``build_spec`` resolves it), so a
    bare ``InstallOptions()`` is the catalogue default. ``max_tokens`` and
    ``reasoning_effort`` are the exception: ``None`` there means "send nothing", so an
    administrator can clear them; the preset defaults for those two enter only through
    ``SystemPreset.default_options``.
    """

    model_id: str | None = None
    model_source: ModelSource | None = None
    max_tokens: int | None = None
    reasoning_effort: ReasoningEffort | None = None
    system_prompt: str | None = None
    max_iterations: int | None = None
    timeout_seconds: int | None = None
    knowledge_bases: tuple[KnowledgeBaseRef, ...] = field(default_factory=tuple)


CLEARABLE_FIELDS: tuple[str, ...] = ("max_tokens", "reasoning_effort")


@dataclass(frozen=True)
class PresetEdit:
    """One administrator request as a *partial* edit, not yet resolved.

    ``values`` are the members set explicitly, ``reset`` the members to return to the
    catalogue defaults, ``clear`` the optional knobs to unset. Resolution against the
    stored spec happens **inside the claiming transaction** (``service._repair``), on
    the row as it is at that moment — never on a snapshot the request took earlier —
    so a member this edit omits always keeps whatever a concurrent, already-accepted
    edit stored there.
    """

    values: dict = field(default_factory=dict)
    reset: tuple[str, ...] = ()
    clear: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not self.values and not self.reset and not self.clear

    def resolve(self, preset: SystemPreset, stored: dict | None) -> InstallOptions:
        """Apply this edit to what is stored (repair) or to the preset defaults
        (first install)."""
        base = options_from_spec(stored) if stored else preset.default_options()
        defaults = preset.default_options()
        changes: dict = {name: getattr(defaults, name) for name in self.reset}
        changes.update({name: None for name in self.clear})
        changes.update(self.values)
        if "knowledge_bases" in changes:
            changes["knowledge_bases"] = tuple(changes["knowledge_bases"])
        return replace(base, **changes)


def build_spec(
    preset: SystemPreset, bucket: str, options: InstallOptions, *, digest: str | None = None
) -> AgentSpec:
    """The server-owned spec for one preset in one workspace.

    Memory: the architect's is explicitly **disabled** (``{"disabled": {}}`` on the
    harness request). The boolean flags cannot express "short-term only" against the
    real API — the shared workspace memory carries long-term strategies, and the
    harness-managed default creates one with SEMANTIC + SUMMARIZATION — so the preset
    opts out of persistent memory altogether: a new session's requirement baseline is
    independent of every earlier one by construction, and the execution role gets no
    memory grant. This disables AgentCore *persistent memory* only — the Launchpad chat
    transcript in the ledger and the CloudWatch logs are untouched. The conversation
    inside one runtime session lives in the harness session itself (memory persists
    context *across* sessions per the service model).

    A preset with ``dedicated_memory`` (the Greenlight steward) is the one exception: its
    turns go to a Memory of its own, short-term events only, so a conversation can go on
    after its Runtime session is reclaimed. The spec says so with ``short_term``; the
    Memory itself is the workspace's (``greenlight_steward.memory``), resolved when the
    harness is built (``deployer.harness``), which is also where its role grant is scoped.

    Skills: the versioned S3 prefix, so the role's ``SkillBundle*`` statements scope to
    exactly this version.

    ``options`` carries the administrator's choices (see ``InstallOptions``); the
    inference knobs are validated by ``AgentSpec`` itself, so an unsupported pairing
    (a reasoning effort on a non-OpenAI model, say) raises here — before any row or
    AWS call — instead of failing inside the deploy job.
    """
    return AgentSpec(
        name=preset.name,
        method="harness",
        model_id=options.model_id or preset.model_id,
        model_source=options.model_source or preset.model_source,
        max_tokens=options.max_tokens,
        reasoning_effort=options.reasoning_effort,
        system_prompt=options.system_prompt or preset.system_prompt,
        tools=[
            ToolRef(
                type="mcp",
                name=AWS_KNOWLEDGE_TOOL_NAME,
                config={"url": AWS_KNOWLEDGE_MCP_URL, "auth": "none"},
            )
        ]
        if preset.knowledge_tool
        else [],
        skills=[preset.skill_uri(bucket, digest)],
        allowed_tools=list(preset.allowed_tools),
        # ``short_term`` on a dedicated-memory preset is the intent only: the deployer
        # resolves the workspace's own steward Memory (``memory_id`` stays None here) and
        # deploys with memory disabled when it cannot be had
        memory={"short_term": preset.dedicated_memory, "long_term": False, "memory_id": None},
        knowledge_bases=list(options.knowledge_bases),
        max_iterations=options.max_iterations or preset.max_iterations,
        timeout_seconds=options.timeout_seconds or preset.timeout_seconds,
    )


# sha256 of every system prompt a preset has shipped as its default, by the
# ``skill_version`` it shipped with. A prompt change ships under a new skill_version
# (``test_preset_prompts_ship_under_their_own_version`` holds them together), so an
# installed preset shows ``update_available``; and a stored prompt that is one of these
# untouched defaults is not an administrator's edit, so a repair takes this build's.
PROMPT_DEFAULTS: dict[str, dict[str, str]] = {
    "aws-agent-solution-architect": {
        "1.5.8": "045a32470006d26165178a7b8d751fdade5fc0c2cadafd8dfd1868aac65e4d37",
        # 1.5.9: Harness proposals start without the native tools; the prompt is unchanged
        "1.5.9": "045a32470006d26165178a7b8d751fdade5fc0c2cadafd8dfd1868aac65e4d37",
    },
    "greenlight-steward": {
        "0.2.0": "f38222ba09eedfa6e4c0ed1fdc50f2f060bc568dac893e706703a09ba00a2b7a",
        # 0.3.0: the dedicated Memory (history survives a reclaimed session); the prompt
        # itself is unchanged
        "0.3.0": "f38222ba09eedfa6e4c0ed1fdc50f2f060bc568dac893e706703a09ba00a2b7a",
    },
}
_DEFAULT_PROMPT_DIGESTS = frozenset(
    digest for versions in PROMPT_DEFAULTS.values() for digest in versions.values()
)


def prompt_digest(prompt: str) -> str:
    return sha256(prompt.encode("utf-8")).hexdigest()


def _edited_prompt(stored: str | None) -> str | None:
    """The stored prompt when an administrator wrote it; ``None`` for a shipped default."""
    if not stored or prompt_digest(stored) in _DEFAULT_PROMPT_DIGESTS:
        return None
    return stored


def options_from_spec(spec: dict) -> InstallOptions:
    """Recover the administrator's choices from a stored preset spec (repair path).

    Faithful, not defaulted: every editable member comes back exactly as stored, so a
    repair with an empty body re-derives the same spec (new bundle release aside) and
    an administrator's earlier edits — including a system prompt that differs from
    this build's constant — survive until an explicit change or reset. A stored prompt
    that is a shipped default (``PROMPT_DEFAULTS``) is no edit: it comes back as ``None``
    so the repair takes this build's default. A knob the
    stored spec never had (pre-SE-040 rows: ``max_tokens``, ``reasoning_effort``)
    stays absent rather than jumping to the catalogue default.
    """
    return InstallOptions(
        model_id=str(spec.get("model_id") or "") or None,
        model_source=spec.get("model_source") or None,
        max_tokens=spec.get("max_tokens"),
        reasoning_effort=spec.get("reasoning_effort"),
        system_prompt=_edited_prompt(spec.get("system_prompt")),
        max_iterations=spec.get("max_iterations"),
        timeout_seconds=spec.get("timeout_seconds"),
        knowledge_bases=tuple(
            KnowledgeBaseRef(**kb) for kb in (spec.get("knowledge_bases") or [])
        ),
    )


def effective_settings(preset: SystemPreset, spec: dict | None) -> dict:
    """The editable members as stored on one installed preset (``None`` when not
    installed); what the console shows and prefills."""
    if not spec:
        return {}
    options = options_from_spec(spec)
    return {
        "model_id": options.model_id or preset.model_id,
        "model_source": options.model_source or preset.model_source,
        "max_tokens": options.max_tokens,
        "reasoning_effort": options.reasoning_effort,
        "system_prompt": options.system_prompt or preset.system_prompt,
        "max_iterations": options.max_iterations or preset.max_iterations,
        "timeout_seconds": options.timeout_seconds or preset.timeout_seconds,
        "knowledge_bases": [kb.model_dump() for kb in options.knowledge_bases],
    }


def default_settings(preset: SystemPreset) -> dict:
    """This build's catalogue defaults for the same members (``knowledge_bases`` is
    always empty by default)."""
    return {
        "model_id": preset.model_id,
        "model_source": preset.model_source,
        "max_tokens": preset.max_tokens,
        "reasoning_effort": preset.reasoning_effort,
        "system_prompt": preset.system_prompt,
        "max_iterations": preset.max_iterations,
        "timeout_seconds": preset.timeout_seconds,
        "knowledge_bases": [],
    }


def skill_release_from_spec(spec: dict) -> tuple[str, str | None] | None:
    """``(version, digest12 | None)`` of the release a stored preset spec points at
    (``…/<version>/`` or the content-addressed ``…/<version>-<digest12>/``)."""
    for path in spec.get("skills") or []:
        marker = f"/{SYSTEM_SKILLS_PREFIX}/"
        if marker in path:
            leaf = path.rstrip("/").rsplit("/", 1)[-1]
            version, sep, digest = leaf.rpartition("-")
            if sep and len(digest) == 12 and all(c in "0123456789abcdef" for c in digest):
                return version, digest
            return leaf, None
    return None


def skill_version_from_spec(spec: dict) -> str | None:
    """The bundle version a stored preset spec points at."""
    release = skill_release_from_spec(spec)
    return release[0] if release else None


def skill_prefix_from_spec(spec: dict) -> str | None:
    """The S3 key prefix (no bucket) the stored spec's Harness actually loads from."""
    for path in spec.get("skills") or []:
        marker = f"/{SYSTEM_SKILLS_PREFIX}/"
        if marker in path and path.startswith("s3://"):
            return path.split("/", 3)[3]
    return None


def bundle_digest(skill_dir: Path) -> tuple[str, list[str]]:
    """Deterministic sha256 over the bundle's sorted relative paths + bytes.

    Reported in the package stage detail so a reviewer can tie a deployed harness back
    to the exact repository revision of the bundle; not a security boundary.
    """
    files = sorted(
        p.relative_to(skill_dir).as_posix() for p in skill_dir.rglob("*") if p.is_file()
    )
    h = sha256()
    for rel in files:
        h.update(rel.encode())
        h.update(b"\0")
        h.update((skill_dir / rel).read_bytes())
        h.update(b"\0")
    return h.hexdigest(), files


@dataclass(frozen=True)
class BundleSnapshot:
    """One immutable in-memory copy of the bundle: the bytes that were validated are
    the bytes that are hashed are the bytes that are uploaded. A mutable checkout
    re-read between those steps can never split the identity."""

    version: str
    digest: str
    files: dict[str, bytes]  # POSIX-relative path → content, sorted keys

    def file_digests(self) -> dict[str, str]:
        return {rel: sha256(body).hexdigest() for rel, body in self.files.items()}

    def release(self) -> dict:
        """What an install pins onto its job and what the manifest records."""
        return {
            "version": self.version,
            "digest": self.digest,
            "files": self.file_digests(),
        }


def _digest_of(files: dict[str, bytes]) -> str:
    h = sha256()
    for rel in sorted(files):
        h.update(rel.encode())
        h.update(b"\0")
        h.update(files[rel])
        h.update(b"\0")
    return h.hexdigest()


def snapshot_bundle(preset: SystemPreset) -> BundleSnapshot:
    """Read the repository bundle ONCE into memory, validate that copy, hash it.

    Validation runs against a temporary directory materialized from the snapshot
    (never against the live checkout), with the same ``validate_bundle`` every member
    skill passes, plus the preset's own invariants: SKILL.md ``version`` equals the
    catalogue's ``skill_version`` (a content change cannot ship under a stale S3
    version directory) and the SKILL.md name equals the reserved agent name. Every
    path is a plain relative POSIX path, so the upload can only land under the
    versioned prefix. Total size is bounded by the shared skill bundle cap.
    """
    root = preset.skill_path()
    files: dict[str, bytes] = {}
    total = 0
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = PurePosixPath(path.relative_to(root).as_posix())
        if rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
            raise ValueError(f"preset '{preset.key}': unsafe bundle path {rel!s}")
        body = path.read_bytes()
        total += len(body)
        if total > SKILL_BUNDLE_MAX_BYTES:
            raise ValueError(
                f"preset '{preset.key}': bundle exceeds {SKILL_BUNDLE_MAX_BYTES} bytes"
            )
        files[str(rel)] = body
    if "SKILL.md" not in files:
        raise ValueError(f"preset '{preset.key}': bundle has no SKILL.md")
    with TemporaryDirectory(prefix="preset-snapshot-") as tmp:
        base = Path(tmp)
        for rel, body in files.items():
            target = base / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        bundle = bundle_from_dir(base)
        validate_bundle(bundle)
        front = parse_frontmatter(files["SKILL.md"].decode("utf-8"))
        if str(front.get("version", "")).strip() != preset.skill_version:
            raise ValueError(
                f"preset '{preset.key}': SKILL.md version {front.get('version')!r} != "
                f"preset skill_version {preset.skill_version!r} — bump both together"
            )
        if bundle.name != preset.name:
            raise ValueError(
                f"preset '{preset.key}': SKILL.md name {bundle.name!r} != {preset.name!r}"
            )
    return BundleSnapshot(
        version=preset.skill_version, digest=_digest_of(files), files=dict(sorted(files.items()))
    )


def bundle_release(preset: SystemPreset) -> dict:
    """The release an install pins onto its job (``{version, digest, files{rel: sha}}``)."""
    return snapshot_bundle(preset).release()


def load_bundle(preset: SystemPreset):
    """Open + validate the repository-side bundle (caller closes it). Kept for
    callers that want the ``SkillBundle`` view; publication uses ``snapshot_bundle``."""
    snapshot_bundle(preset)  # same invariants, raised the same way
    return bundle_from_dir(preset.skill_path())
