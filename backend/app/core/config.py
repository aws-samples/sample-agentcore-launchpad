"""Application settings.

Sources, in ascending precedence: defaults < config/launchpad.yaml < environment
< init kwargs. `config/launchpad.yaml` is written by the bootstrap script
(phase 2) with real resource ARNs; before bootstrap the defaults keep the app
runnable locally.
"""

import ipaddress
import shutil
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_FILE = REPO_ROOT / "config" / "launchpad.yaml"
DATA_DIR = REPO_ROOT / "data"


def load_yaml_config(path: Path = CONFIG_FILE) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


class _YamlSource(PydanticBaseSettingsSource):
    def __call__(self) -> dict[str, Any]:
        # Late-bind CONFIG_FILE so tests can repoint it.
        return load_yaml_config(CONFIG_FILE)

    def get_field_value(self, field, field_name):  # pragma: no cover - unused hook
        return None, field_name, False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LAUNCHPAD_", extra="ignore")

    app_name: str = "AgentCore Launchpad"
    version: str = "0.1.0"
    region: str = "us-west-2"
    database_url: str = f"sqlite:///{DATA_DIR / 'launchpad.db'}"
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]

    # Where a browser reaches this console (scheme + host [+ port], no path).
    # Feeds the as_user (3LO) OAuth return URL below; the dev default matches
    # the vite dev server the CORS default already trusts.
    public_base_url: str = "http://localhost:5173"
    # The exact page AgentCore Identity redirects to after IdP consent. Empty =
    # derived as {public_base_url}/auth/return; set explicitly only behind a
    # path-rewriting proxy. Deployers inject it as LAUNCHPAD_OAUTH_RETURN_URL
    # and allow-list it on the agent's workload identity (deployer/return_url.py).
    oauth_return_url: str = ""

    def resolved_oauth_return_url(self) -> str:
        return self.oauth_return_url or f"{self.public_base_url.rstrip('/')}/auth/return"

    # `start.py` already exports LAUNCHPAD_RUN_MODE for its children; this field
    # is what finally consumes it. The security posture keys off this single
    # value instead of each control guessing at production-ness on its own:
    # secure cookies + HSTS (see routers.auth.cookie_secure), local execution
    # (see local_exec_enabled), and the create_app() open-console assertion.
    run_mode: Literal["dev", "prod"] = "dev"

    # Optional local operator gate for the console. This remains independent
    # from Cognito demo users and the public /v1 API-key surface.
    # `auth_username`/`auth_password` describe the built-in admin, which is
    # config-driven only (never a `users` row) so it can never be locked out
    # from the console.
    auth_username: str = Field(default="admin", min_length=1, max_length=64)
    auth_password: SecretStr | None = None
    # A password the built-in admin set on the console (a hash in the ledger,
    # app/services/admin_credential.py) takes precedence over `auth_password`.
    # Break-glass: `true` ignores that override, so `auth_password` signs in again
    # (the other way is `scripts/reset_admin_password.py`, which deletes it).
    auth_admin_password_override_disabled: bool = False
    # Effective value is `auth_cookie_secure or run_mode == "prod"` — read it
    # through `routers.auth.cookie_secure()`, never directly, so prod is secure
    # by default while yaml can still force it on in dev.
    auth_cookie_secure: bool = False

    # An unauthenticated console refuses non-loopback callers (T1). This is the
    # explicit "I accept an open console on a reachable interface" override; the
    # hermetic test suite sets it because it runs without a password on purpose.
    allow_open_console: bool = False

    # Self-service registration for the console (only meaningful while the gate
    # is enabled — an open console has no accounts to register).
    auth_registration_enabled: bool = True
    # Default: a new registration waits in `pending` until an admin approves it,
    # and its validity window starts at approval. Set false for the older
    # instant-activation behavior.
    auth_registration_require_approval: bool = True
    auth_registration_valid_days: int = Field(default=7, gt=0, le=3650)
    # While this many registrations already wait for approval, a new one is refused
    # (`auth.registration_queue_full`) — the bound on a flood that rotates IPs past
    # the per-IP limit below. 0 = no cap. Only counts with approval required.
    auth_registration_max_pending: int = Field(default=200, ge=0)
    # Shown under the sign-in form while registration is closed by
    # `auth_registration_enabled: false` (`registration_closed_notice` in
    # /api/auth/status); "" shows the console's generic "contact an administrator".
    auth_registration_closed_notice: str = Field(default="", max_length=500)

    # Throttling of the two anonymous auth endpoints (app/services/auth_throttle.py).
    # The client is the transport peer unless the request came through a trusted
    # proxy: the peer is one of `auth_trusted_proxies`, or uvicorn's default
    # proxy-headers middleware (it trusts 127.0.0.1) already rewrote the peer to an
    # X-Forwarded-For entry with port 0 — what the app sees behind nginx on
    # loopback. Then it is the `auth_trusted_proxy_hops`-th
    # X-Forwarded-For entry from the right — the address the outermost trusted
    # proxy saw. Each trusted proxy that APPENDS to the header counts as one hop:
    # CloudFront → nginx (passing the header through) → uvicorn is 1; when nginx
    # appends too (`$proxy_add_x_forwarded_for`) it is 2. 0 ignores the header.
    # Everything left of that entry is client-supplied and never read.
    auth_trusted_proxy_hops: int = Field(default=0, ge=0, le=5)
    auth_trusted_proxies: list[str] = ["127.0.0.1/32", "::1/128"]
    # Optional header an edge writes itself as "address:port" and the viewer cannot
    # forge — `CloudFront-Viewer-Address` (enable it in the distribution's origin
    # request policy). Read first, with the same trusted-peer rule; when absent or
    # unparseable the X-Forwarded-For hop rule above applies. "" = not used.
    auth_client_ip_header: str = Field(default="", max_length=64)
    # Per client IP, sliding window; a limit of 0 disables that limiter.
    auth_register_rate_limit: int = Field(default=10, ge=0)
    auth_register_rate_window_s: int = Field(default=3600, gt=0)
    auth_login_rate_limit: int = Field(default=30, ge=0)
    auth_login_rate_window_s: int = Field(default=300, gt=0)
    # After this many consecutive wrong passwords for one username from one client
    # IP, that pair is locked out for `base` seconds, doubling per further failure
    # up to `max`. Keyed on the pair, so a stranger cannot lock a real user out
    # from elsewhere. 0 disables the lockout.
    auth_login_lockout_threshold: int = Field(default=5, ge=0)
    auth_login_lockout_base_s: int = Field(default=60, gt=0)
    auth_login_lockout_max_s: int = Field(default=900, gt=0)
    # "Company email" is enforced as a free-/disposable-mail blacklist. An
    # operator can pin their own corporate domains with the allow list, which
    # short-circuits the blacklist when non-empty.
    auth_allowed_email_domains: list[str] = []
    auth_blocked_email_domains: list[str] = [
        # global free mail
        "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.jp", "ymail.com",
        "hotmail.com", "outlook.com", "live.com", "msn.com", "aol.com",
        "icloud.com", "me.com", "mac.com", "proton.me", "protonmail.com",
        "gmx.com", "gmx.de", "zoho.com", "mail.com", "mail.ru",
        "yandex.com", "yandex.ru",
        # CN free mail
        "qq.com", "foxmail.com", "163.com", "126.com", "yeah.net",
        "sina.com", "sina.cn", "sohu.com", "tom.com", "21cn.com",
        "139.com", "189.cn", "aliyun.com",
        # disposable
        "mailinator.com", "guerrillamail.com", "10minutemail.com",
        "tempmail.com", "temp-mail.org", "trashmail.com", "throwawaymail.com",
        "yopmail.com", "sharklasers.com", "getnada.com", "dispostable.com",
    ]

    # Populated by bootstrap (phase 2+); empty until then.
    account_id: str = ""
    resources: dict[str, Any] = {}
    # Optional, operator-owned bindings for a single Dev workshop project.
    refund_workshop: dict[str, str] = {}
    # Optional, operator-owned: AWS Greenlight for Agents (app/greenlight_steward). Empty =
    # off. Keys: plugin_dir (the fetched plugin's skills/agent-policies folder, never in
    # this repository), dogwood (the dogwood CLI's full path), uv (else PATH), model_id
    # (else the preset's GPT-6.1 Sol), results_bucket / results_prefix (else the
    # artifacts bucket under greenlight/<scope>/), regions (the preview's, default
    # us-east-1), accounts (optional preview allowlist), allow_unverified_plugin (run a
    # plugin release other than the reviewed 0.2.2), isolation ({role_arn, launcher}: the
    # plugin in an OS sandbox with narrowed credentials), admin_only (only administrators
    # use the steward), members_read (with admin_only: members read its page).
    # See docs/greenlight.md.
    greenlight_steward: dict[str, Any] = {}

    # Each agent gets its own least-privilege execution role derived from its spec
    # (app/services/agent_iam.py) instead of every agent assuming one shared role.
    # The escape hatch exists because an over-tight policy fails at *invoke* time,
    # not deploy time: an operator hitting that needs a way back without a code
    # change. Turning it off reverts to the shared role.
    per_agent_execution_roles: bool = True
    # Warn on the Overview surface once this many Launchpad-managed roles exist.
    # The IAM default quota is 1000 roles per account, consumed one per agent.
    agent_role_count_warn_threshold: int = Field(default=800, gt=0)

    # How long a deploy waits for a Harness to leave CREATING/UPDATING (READY). An
    # UpdateHarness that re-provisions the backing runtime took ~6 min on 2026-12-20
    # (v3 accepted 07:51:06, READY 07:57:21 — past the old 300 s wait, which then
    # failed an agent AWS went on to finish); the runtime wait allows 20 min for the
    # same service. Past it the deploy fails as `HarnessPublishTimeout`, which the
    # agent detail re-checks against AWS (deployer/harness_reconcile.py).
    harness_ready_timeout_s: int = Field(default=1200, gt=0)

    # Container image supply chain (T10). The gate runs after the push, before the
    # image can back a runtime. The threshold and the off switch are configurable
    # on purpose: an un-overridable gate strands every agent the first time a base
    # image picks up a CVE, and an operator needs a way to ship anyway knowingly.
    image_scan_enabled: bool = True
    image_scan_block_severities: list[str] = ["CRITICAL"]
    image_scan_timeout_s: int = Field(default=300, gt=0)

    # The manylinux level the zip deploy paths resolve/install Python wheels for
    # (consumed via app/core/runtime_target.py — see its module docstring for the
    # measured evidence: AgentCore Runtime = AL2023, glibc 2.34, aarch64,
    # 2026-09-18). manylinux_2_28 matches what current wheel builders publish;
    # "manylinux2014" is the documented safe fallback (the official docs'
    # conservative recommendation) if a runtime image ever reports older glibc.
    runtime_python_platform: str = Field(
        default="manylinux_2_28", pattern=r"^manylinux(2014|_2_\d+)$"
    )

    # AgentCore synchronous runtime requests may run for up to 15 minutes.
    # Keep the SDK read timeout above that service limit so buffered agents can
    # return their final response.
    agentcore_read_timeout_s: int = Field(default=1000, gt=0)
    # Runtimes built from a platform template (Strands zip, Claude SDK container) send a
    # heartbeat at least every 15 s while they work, so this much silence on their
    # stream means the stream is dead, not that the agent is thinking. Without it a
    # stalled InvokeAgentRuntime stream held a release-gate replay for the full
    # ``agentcore_read_timeout_s`` (live 2026-10-13: 1 of 24 replays, 1000 s).
    agentcore_heartbeat_read_timeout_s: int = Field(default=120, gt=0)
    # AgentCore Memory reads and writes answer in well under a second. With the
    # runtime's 1000 s read timeout a stalled ListEvents held a calibration-task
    # create past CloudFront's 60 s for good (live 2026-10-18); a short timeout and
    # one retry turn that stall into a fast fresh attempt.
    agentcore_memory_read_timeout_s: int = Field(default=15, gt=0)
    # Read timeout for request/response AgentCore data-plane APIs (A/B tests,
    # recommendations, batch-evaluation reads) — see ``api_data_client``.
    agentcore_api_read_timeout_s: int = Field(default=60, gt=0)

    # The longest a synchronous invoke (console /invoke, public /v1 invoke) waits
    # before answering 504 invoke.timeout with the session id and the streaming
    # route; the turn keeps running (services/sync_deadline.py). 50 s stays under
    # CloudFront's default 60 s origin read timeout. 0 = no deadline, for a
    # deployment with no proxy timeout in front of it.
    sync_invoke_deadline_s: int = Field(default=50, ge=0)

    # How many experiment/canary replay prompts are posted through the A/B gateway
    # at once (optimization.service.send_gateway_traffic). Each prompt is an
    # independent session, so this only trades wall clock against how hard the
    # target runtime is pushed; the effective value is clamped to
    # TRAFFIC_MAX_CONCURRENCY, never raised by it. Only the lower direction is
    # interesting in practice: an operator hitting AgentCore throttling needs to
    # dial this to 3 from yaml/env, and a too-large value must clamp rather than
    # refuse to boot the app — hence no upper bound here.
    traffic_concurrency: int = Field(default=10, ge=1)

    # How many evaluation runs (batch evaluations / insights analyses) execute
    # concurrently. The default and upper bound match AgentCore's hard quota of
    # 5 active batch evaluations per account. Lower this setting when other
    # batch-eval consumers in the same account need reserved headroom.
    eval_max_concurrent_runs: int = Field(default=5, ge=1, le=5)

    # How long one evaluation run waits for its AWS batch evaluation (evaluator,
    # insights and online-report runs alike). Measured 2026-09-27: a 16-session x
    # 10-evaluator batch finished after 45 min; the old poll budgets gave up at
    # 10-30 min and failed a run AWS then completed. A run that still outlives this
    # can be re-checked (POST /api/eval/runs/{id}/recheck).
    eval_batch_wait_s: int = Field(default=7200, ge=60, le=86400)

    # Models the platform itself calls (not the models of the agents users build).
    # Each is overridable as LAUNCHPAD_<FIELD> — scripts/switch_models.py probes the
    # account and writes them to an EnvironmentFile for accounts that cannot invoke
    # the defaults (e.g. no OpenAI / Anthropic access); an administrator can also
    # override them on the console's Models page (ledger ``platform_settings``,
    # applied in-process by app.services.model_settings), which wins over env.
    # See docs/setup.md "Choosing models".
    # Default model of a new agent (the Create Agent wizard pre-selects it; a spec
    # submitted without a model_id gets it).
    agent_default_model_id: str = "global.moonshotai.kimi-k3"
    # Intent clustering (Observe intent view) and the try-chat suggested questions.
    platform_model_id: str = "global.anthropic.claude-sonnet-5-5"
    # Default LLM-as-judge model of custom / derived AgentCore evaluators, and the
    # model to retry on when AgentCore's evaluator validation refuses the judge
    # (empty = no fallback; the refusal surfaces).
    judge_model_id: str = "global.openai.gpt-6.1-sol"
    judge_fallback_model_id: str = "global.anthropic.claude-sonnet-5-5"
    # Default model of agents the architect assistant proposes (managed Harness).
    assistant_model_id: str = "global.openai.gpt-6.1-sol"
    # Default model of the system architect agent on a new install. reasoning_effort
    # is preset only when this is an OpenAI model (the only family that takes it).
    architect_model_id: str = "global.openai.gpt-6-astra"
    # Model of the architect assistant's confirmed-items digest (assistant-context C2,
    # D-2); empty = agent_default_model_id (the workspace's cheap default).
    assistant_digest_model_id: str = ""
    # Per-project Bedrock application inference profiles for isolated projects (projects
    # design §10.8): cost per project at the model call; off until verified live.
    project_inference_profiles: bool = False
    # The agent-project rule's one switch (services/agent_project_settings): when true a
    # new agent may also be filed under a workspace `default` project (no department
    # needed there). Off = only a department's business project. An administrator can
    # override it on the console (a `platform_settings` row wins over env / yaml).
    agent_allow_default_project: bool = False
    # The architect assistant's replay budget (assistant-context C3): half the
    # architect model's input context window, in estimated tokens, capped at
    # assistant_replay_max_tokens; the other half stays free for the turn's own tool
    # results and output. The window is this override when > 0, else the model's
    # entry in model_context_windows / a refreshed model_prices entry's
    # max_input_tokens (longest substring key wins); with neither the replay keeps
    # the 160 000-character budget.
    assistant_context_window_tokens: int = 0
    assistant_replay_max_tokens: int = 200_000
    assistant_replay_max_turns: int = 12
    # Input context windows (tokens) by model-id substring, for models whose
    # model_prices entry carries no max_input_tokens. Overridable in launchpad.yaml.
    model_context_windows: dict[str, int] = {}
    # Default simulated-user (actor) model the console pre-selects for persona
    # scenarios; it must accept Converse forced tool choice (any / tool).
    actor_model_id: str = "global.openai.gpt-6-luna"
    # Model of a Strands Studio canvas node that names none.
    studio_fallback_model_id: str = "global.anthropic.claude-sonnet-5-5"
    # Default of the Claude Agent SDK ("container") method — Claude models only.
    claude_sdk_model_id: str = "global.anthropic.claude-sonnet-5-5"
    # Model of the AWS Greenlight steward preset (app/greenlight_steward) when an
    # administrator installs or repairs it; ``greenlight_steward.model_id`` wins when set.
    greenlight_steward_model_id: str = "global.openai.gpt-6.1-sol"
    # The features that run on Anthropic Claude models only: the Claude Agent SDK
    # ("container") creation method, Strands Studio's AI fix and Skill Lab. False
    # (env LAUNCHPAD_CLAUDE_ONLY_FEATURES_ENABLED=false) for an account that cannot
    # invoke Claude: the console hides them and their routes answer 409
    # ``features.claude_only_disabled`` (app/services/claude_features.py).
    claude_only_features_enabled: bool = True

    # 3rd-party recommendation providers for the experiment RECOMMEND stage
    # (app/optimization/providers). Model ids are Bedrock Converse
    # inference-profile ids invoked through the workspace client funnel; the list
    # is what the console offers, the default leads it. GPT-5.6 Sol is invocable
    # via Converse in us-west-2 too (unlike Mantle for harnesses) — live-verified.
    prompt_opt_default_model_id: str = "global.anthropic.claude-opus-5-5"
    prompt_opt_models: list[str] = [
        "global.anthropic.claude-opus-5-5",
        "global.anthropic.claude-sonnet-5-5",
        "global.anthropic.claude-sonnet-4-6",
        "us.openai.gpt-5.6-sol",
    ]
    # Sessions a provider reads from the pinned run (worst-first + a best-scoring
    # contrast set) and the reflection call's output budget.
    prompt_opt_max_sessions: int = Field(default=30, ge=3, le=100)
    # 8192: a two-component reflection (prompt + several tool descriptions) ran past
    # 4096 on Claude Sonnet 5 (live, 2026-09-03); the provider doubles once on truncation.
    prompt_opt_max_tokens: int = Field(default=8192, ge=512, le=16000)
    # Read timeout of the reflection call. Claude Opus 5 over 30 sessions runs far
    # past botocore's 60 s default (prod, 2026-09-03: five silent re-sends, then
    # ReadTimeoutError); the call streams, so this bounds the gap between chunks.
    prompt_opt_read_timeout_s: int = Field(default=900, gt=0)

    # Studio local-debug (un-deployed flow execution + AI fix). The control-plane
    # backend env has no strands/openai; generated code runs in the dedicated
    # interpreter provisioned by scripts/setup_exec_env.sh. Endpoints return a
    # friendly 503 pointing at that script when the interpreter is missing.
    studio_exec_python: str = str(DATA_DIR / "exec-venv" / "bin" / "python")
    execute_timeout_s: float = 300.0
    # Which sandbox runs the generated code. "subprocess" = the historical path
    # (dedicated host interpreter + rlimits + optional uid drop); "docker" = a
    # one-shot container per run from studio_exec_docker_image, provisioned by
    # scripts/setup_exec_docker.sh. Selecting docker is itself the operator's
    # prod opt-in: the code no longer runs on the control-plane host, so
    # local_exec_enabled() serves the endpoints in prod without also setting
    # LAUNCHPAD_STUDIO_LOCAL_EXEC_ENABLED=true.
    studio_exec_backend: Literal["subprocess", "docker"] = "subprocess"
    studio_exec_docker_image: str = "launchpad-studio-exec:latest"
    # The docker-compatible CLI every container call shells out to (the docker
    # exec backend, its e2e and the local container smoke). "auto" = `docker`
    # if it is on PATH, else `finch` (macOS hosts without Docker Desktop);
    # any other value is used as-is. Read it through resolve_container_cli().
    container_cli: str = "auto"
    # Docker network the exec containers join. Empty = docker's default bridge.
    # Set to the network created by scripts/setup_exec_docker.sh --harden-net
    # (whose subnet a DOCKER-USER rule blocks from IMDS) when running with
    # studio_exec_forward_aws_credentials=false.
    studio_exec_docker_network: str = ""
    # Running caller-supplied Python is the platform's sharpest edge (T2), so it
    # is off in prod unless an operator explicitly accepts the risk. None = derive
    # from run_mode; read it through `services.local_exec.local_exec_enabled()`.
    studio_local_exec_enabled: bool | None = None
    # Dedicated OS user the execution subprocess drops to, created by
    # scripts/setup_exec_env.sh together with a firewall rule denying that uid
    # egress to the instance metadata service. Empty = no uid drop (the child
    # then keeps the backend's own uid, and IMDS stays reachable to code that
    # asks for it directly — Linux-only hardening).
    studio_exec_user: str = ""
    # The default Mantle path mints its bearer token from the ambient AWS
    # credentials, so local debug works off the operator's profile with no API key
    # (scripts/setup_exec_env.sh). Forwarding them is therefore on by default;
    # turning it off is the hardened posture and obliges the caller to supply
    # bedrock_api_key / openai_api_key with the request.
    studio_exec_forward_aws_credentials: bool = True
    # Resource ceilings for that subprocess, alongside the existing timeout.
    studio_exec_memory_mb: int = Field(default=2048, gt=0)
    studio_exec_cpu_seconds: int = Field(default=300, gt=0)
    studio_exec_max_processes: int = Field(default=64, gt=0)
    studio_exec_max_file_mb: int = Field(default=256, gt=0)
    # Studio AI Fix as a whole. Off by default: turning it on is not recommended until
    # a security fix for this feature is released. Off, its route answers 403
    # ``studio.ai_fix.disabled`` and the console offers no button; the rest of Studio
    # does not depend on it.
    studio_ai_fix_enabled: bool = False
    # AI-fix coding backend (slice 3 consumes these; declared here so the whole
    # local-debug surface shares one settings block).
    codegen_backend: str = "claude"
    codegen_model: str = "global.anthropic.claude-sonnet-5-5"
    codegen_timeout_s: float = 180.0
    codegen_max_repair_rounds: int = 2

    # Skill Lab (vendored SkillOpt integration). Evaluation/training CLIs from
    # vendor/skillopt run as subprocesses in the dedicated interpreter below
    # (provisioned by bootstrap from vendor/skillopt/requirements-launchpad.txt);
    # the backend process itself never imports the vendored tree. Rollout
    # execution goes to the launchpad_skill_lab_worker AgentCore runtime; the
    # judge/optimizer role calls Bedrock directly (bedrock_chat backend).
    skill_lab_python: str = str(DATA_DIR / "skill-lab-venv" / "bin" / "python")
    skill_lab_max_concurrent_jobs: int = Field(default=1, ge=1, le=4)
    # Judge default: GPT-6.1 Sol (the upstream studio used gpt-5.6-sol). Must be a
    # Converse inference-profile id (the bedrock_chat judge rejects bare model ids);
    # the global profile serves every workspace region. The agentic judge routes
    # it by family — openai.* runs on the host codex CLI with the same profile id
    # (runner.judge_exec_route).
    skill_lab_judge_model_id: str = "global.openai.gpt-6.1-sol"
    skill_lab_target_model_id: str = "global.anthropic.claude-opus-5-5"
    # Default target model for the codex_exec backend: an inference-profile id
    # the baked codex config invokes through its amazon-bedrock-runtime provider
    # (codex does its own model resolution; metadata comes from the catalog below,
    # and an id the catalog lacks runs on codex's fallback metadata).
    skill_lab_codex_target_model_id: str = "global.openai.gpt-6.1-sol"
    # Default reasoning effort of the TARGET rollout (and of taskgen generation)
    # when a job's params omit `effort`: codex gets it as model_reasoning_effort,
    # the claude CLI as --effort. One of runner.EFFORTS; the agentic judge keeps
    # its own fixed "low".
    skill_lab_target_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    # Bedrock model catalog staged into the worker image's codex-home. Read from
    # the backend host at build-context assembly; `{}` fallback when absent. The
    # file embeds proprietary model instructions, so it is never committed.
    skill_lab_codex_catalog_path: str = "~/.codex/model-catalogs/bedrock-models.json"
    # Sandbox launcher argv (shlex-split) for the agentic judge's artifact
    # parsers — runs on the backend HOST (upstream architecture; the worker
    # microVM cannot run bubblewrap). Strict-AppArmor hosts where unprivileged
    # bwrap is blocked set "sudo -n bwrap" (upstream's SKILLOPT_JUDGE_SANDBOX
    # escape hatch); the vendored fail-closed boundary probe still applies.
    skill_lab_judge_sandbox: str = "bwrap"
    # Reports the claude CLI version baked into the exec-worker image. The
    # Dockerfile's `ARG CLAUDE_CLI_VERSION` is what the build actually uses (and
    # what the image's content hash covers); this mirrors it for display, with
    # parity asserted in tests/test_skill_lab_foundation.py — bump both together.
    skill_lab_worker_cli_version: str = "2.1.294"
    # Same mirror/parity contract for the codex CLI (`ARG CODEX_CLI_VERSION`).
    skill_lab_worker_codex_version: str = "0.166.0"

    # Coding agent (app/coding): the models a coding turn may pick, all invoked by
    # codex's built-in `amazon-bedrock-runtime` provider (bedrock-runtime
    # /openai/v1, SigV4 with the coding runtime's role — never Mantle). The
    # runtime role's model grant is derived from this list at install, so adding a
    # model needs a repair (re-install) before a turn can use it.
    coding_models: list[str] = [
        "global.openai.gpt-6.1-sol",
        "global.openai.gpt-6-sol",
        "global.openai.gpt-6-astra",
    ]
    coding_default_model: str = "global.openai.gpt-6.1-sol"
    # codex reasoning effort per turn (`turn/start.effort`)
    coding_efforts: list[str] = ["low", "medium", "high", "xhigh"]
    coding_default_effort: str = "medium"
    # The coding watcher thread (`app.coding.watcher`): settles turns no browser is
    # streaming and snapshots saved files. On by default — a turn runs in its
    # microVM whether or not anyone watches it; LAUNCHPAD_CODING_WATCHER_ENABLED=
    # false is the off switch (the hermetic suite uses it).
    coding_watcher_enabled: bool = True
    # Turn on trace delivery (TRACES → X-Ray, the console's "Enable tracing") for each
    # deployed agent's runtime — a Harness's backing runtime — in the register stage,
    # and remove it on delete (services/resource_traces). Without it AgentCore cost
    # visibility prices only the model calls, never Runtime compute, Memory or
    # Gateway. LAUNCHPAD_AGENT_TRACE_DELIVERY=false is the off switch.
    agent_trace_delivery: bool = True
    coding_watcher_interval_s: int = 15

    # Advisory USD-per-1M-token prices for observability cost estimates.
    # Keys are substring-matched against gen_ai.request.model ids; unknown
    # models report tokens with a null cost. Overridable in launchpad.yaml,
    # and refreshed from litellm's public price file by
    # app.services.model_prices (manual button + periodic daemon).
    model_prices: dict[str, Any] = {
        # sonnet-5 is not in litellm's public price file yet, so this entry
        # mirrors Sonnet 4.6 rather than being sourced — without it the
        # observability page reports sonnet-5 tokens with a null cost. The
        # refresher overwrites it once upstream publishes the real numbers.
        "sonnet-5": {"input": 3.0, "output": 15.0},
        "sonnet-4-6": {"input": 3.0, "output": 15.0},
        "opus-4-8": {"input": 5.0, "output": 25.0},
        "sonnet-4-5": {"input": 3.0, "output": 15.0},
        "nemotron-nano": {"input": 0.2, "output": 0.6},
        # global.amazon.nova-2-lite-v1:0 has no litellm key of its own (only the
        # bare + us./eu./apac. ids), so a box that has not refreshed yet would
        # report Nova 2 Lite traffic with a null cost. Numbers are litellm's
        # bare amazon.nova-2-lite-v1:0 = the global-profile price.
        "nova-2-lite": {"input": 0.3, "output": 2.5},
        # Z.AI GLM on Bedrock, from https://aws.amazon.com/bedrock/pricing/
        # (Standard tier, read 2026-10-08). The longest matching key wins, so the
        # US cross-region profile gets its own entry over the global one, and
        # glm-4.7-flash over glm-4.7. GLM-5 / 4.7 / 4.7 Flash are the US in-region
        # rates (N. Virginia, Ohio, Oregon); the page lists no cache rates for them.
        "glm-5.3": {"input": 1.68, "output": 5.28, "cache_read": 0.312, "cache_write": 2.10},
        "us.zai.glm-5.3": {
            "input": 1.848, "output": 5.808, "cache_read": 0.3432, "cache_write": 2.31,
        },
        "glm-5": {"input": 1.00, "output": 3.20},
        "glm-4.7": {"input": 0.60, "output": 2.20},
        "glm-4.7-flash": {"input": 0.07, "output": 0.40},
        # OpenAI GPT-6 on Bedrock (Standard tier, short context). The unprefixed
        # keys are the Global CRIS price; US Geo CRIS and Mantle in-Region carry the
        # 10% premium. Sol from its Bedrock model card (read 2026-10-12), Astra and
        # Luna from litellm's global.* entries (2026-10-14). The bare Mantle id
        # `openai.gpt-6-sol` matches the global key (a substring map cannot tell it
        # from `global.`), so its estimate is 10% low until the refresher writes the
        # exact id. Long-context (> 272K input) pricing is not modelled.
        "gpt-6-sol": {"input": 2.00, "output": 10.00, "cache_read": 0.20, "cache_write": 2.50},
        "us.openai.gpt-6-sol": {
            "input": 2.20, "output": 11.00, "cache_read": 0.22, "cache_write": 2.75,
        },
        "gpt-6-astra": {
            "input": 10.00, "output": 50.00, "cache_read": 1.00, "cache_write": 12.50,
        },
        "gpt-6-luna": {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125},
        # GPT-6.1 Sol: litellm's global./us. bedrock_converse entries (read 2026-10-14);
        # the Price List API carries no GPT-6 rows. Not a substring of `gpt-6-sol` (nor
        # the reverse), so each family keeps its own rate.
        "gpt-6.1-sol": {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_write": 2.50},
        "us.openai.gpt-6.1-sol": {
            "input": 2.20, "output": 11.00, "cache_read": 0.11, "cache_write": 2.75,
        },
        # GPT-6.1 Terra: Bedrock model card, Standard tier, short context (<= 272K
        # input), read 2026-11-02 —
        # https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-1-terra.html
        # (the Price List API has no GPT-6.x rows yet). Global CRIS = OpenAI rates; US
        # Geo CRIS and Mantle In-Region carry the 10% premium. The bare Mantle id
        # `openai.gpt-6.1-terra` matches the global key, 10% low until the refresher
        # writes the exact id (same trade-off as GPT-6 Sol above).
        "gpt-6.1-terra": {
            "input": 1.00, "output": 5.00, "cache_read": 0.05, "cache_write": 1.25,
        },
        "us.openai.gpt-6.1-terra": {
            "input": 1.10, "output": 5.50, "cache_read": 0.055, "cache_write": 1.375,
        },
        # DeepSeek / Moonshot Kimi on Bedrock (Standard tier, on-demand, US East),
        # read 2026-10-12 from https://aws.amazon.com/bedrock/pricing/ and the AWS
        # Price List API (service AmazonBedrock, us-east-1); litellm agrees
        # (2026-10-14). Longest key wins, so the US Kimi K3 profile gets its own
        # entry over the global one.
        "deepseek.v3.2": {"input": 0.62, "output": 1.85},
        "deepseek.v3-v1": {"input": 0.58, "output": 1.68},
        "deepseek.r1": {"input": 1.35, "output": 5.40},
        "kimi-k2.5": {"input": 0.60, "output": 3.00},
        "kimi-k2-thinking": {"input": 0.60, "output": 2.50},
        "kimi-k3": {"input": 3.00, "output": 15.00, "cache_read": 0.30, "cache_write": 3.75},
        "us.moonshotai.kimi-k3": {
            "input": 3.30, "output": 16.50, "cache_read": 0.33, "cache_write": 4.125,
        },
        # Amazon Ergo-1.0 (re:Invent 2026), Bedrock model card, Standard tier, read
        # 2026-12-02 — https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-ergo-1-0.html
        # Inference profiles only (the bare id refuses on-demand). Global CRIS is the
        # unprefixed key; US Geo CRIS carries the 10% premium.
        "ergo-1.0": {"input": 1.00, "output": 3.00, "cache_read": 0.03, "cache_write": 1.25},
        "us.amazon.ergo-1.0": {
            "input": 1.10, "output": 3.30, "cache_read": 0.033, "cache_write": 1.375,
        },
    }
    model_prices_meta: dict[str, Any] = {}  # written by the price refresher
    # eval-cost §1.2: overrides of the evaluation unit prices (runtime vCPU / GB-hour,
    # managed evaluator per 1K tokens…) app.dlc.cost.DEFAULT_EVAL_PRICES names; keys
    # left out keep their defaults
    eval_cost_prices: dict[str, Any] = {}
    model_prices_source_url: str = (
        "https://raw.githubusercontent.com/BerriAI/litellm/main/"
        "model_prices_and_context_window.json"
    )
    model_prices_refresh_hours: int = 24  # 0 disables the periodic refresher

    # Online update (docs/design online-update §2.1): where the console pulls new
    # commits from. Deployment configuration, never a request parameter — the API
    # takes no URL or branch, and only a fast-forward of the running commit is
    # accepted. `update_enabled` None = on when the systemd updater is installed
    # (backend/scripts/install_updater.sh); false turns the whole feature off.
    update_repo: str = "https://github.com/aws-samples/sample-agentcore-launchpad"
    update_branch: str = "main"
    update_enabled: bool | None = None
    # Prepare refuses to start below this much free disk under DATA_DIR, and fails
    # a stage that grows past the cap (`update.disk_low`).
    update_min_free_gb: float = Field(default=3.0, ge=0)
    update_stage_max_gb: float = Field(default=6.0, gt=0)

    @field_validator("auth_trusted_proxies")
    @classmethod
    def _valid_proxy_networks(cls, value: list[str]) -> list[str]:
        # a typo here would silently stop honouring X-Forwarded-For (every client
        # then shares the proxy's address and its rate-limit bucket): fail at startup
        for entry in value:
            ipaddress.ip_network(entry.strip(), strict=False)
        return [entry.strip() for entry in value]

    @model_validator(mode="after")
    def _seed_model_prices(self) -> "Settings":
        # launchpad.yaml carries its own model_prices map (the refresher persists
        # it), which would hide every price added to the defaults after that file
        # was written. Fill in the default entries it lacks; an entry it has —
        # refreshed or edited by hand — still wins.
        defaults = type(self).model_fields["model_prices"].default or {}
        missing = {k: v for k, v in defaults.items() if k not in self.model_prices}
        if missing:
            self.model_prices = {**missing, **self.model_prices}
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _YamlSource(settings_cls),
            file_secret_settings,
        )


def resolve_container_cli(value: str = "auto") -> str:
    """The container CLI to invoke for setting value ``value``.

    "auto" (or empty) picks `docker` if it is on PATH, else `finch`, else the
    bare name "docker" — so a host with neither still gets the familiar
    "docker is not installed" refusal. An explicit value is returned as-is.
    """
    if value and value != "auto":
        return value
    return shutil.which("docker") or shutil.which("finch") or "docker"


# ── console overrides ─────────────────────────────────────────────────────────
# Fields an administrator overrode on the console (`platform_settings` rows: the model
# roles of services/model_settings, the agent-project switch of
# services/agent_project_settings). Precedence is console > env > launchpad.yaml >
# default, so every Settings object `get_settings` builds gets this overlay applied —
# a runtime `get_settings.cache_clear()` (the price refresher, a bootstrap writing
# launchpad.yaml) rebuilds from env / yaml and must not drop a console value. Loaded
# from the ledger at startup and updated by each console write; reading it is a dict
# copy under the lock, never a query.
_CONSOLE_OVERLAY: dict[str, Any] = {}
_OVERLAY_LOCK = threading.Lock()


def console_overrides() -> dict[str, Any]:
    """A copy of the console overlay (field → value)."""
    with _OVERLAY_LOCK:
        return dict(_CONSOLE_OVERLAY)


def set_console_override(field: str, value: Any) -> None:
    """Record a console value and apply it to the cached Settings now."""
    if field not in Settings.model_fields:
        raise KeyError(field)
    with _OVERLAY_LOCK:
        _CONSOLE_OVERLAY[field] = value
    setattr(get_settings(), field, value)


def clear_console_override(field: str) -> None:
    """Drop a console value; the cached Settings goes back to env / yaml / default."""
    with _OVERLAY_LOCK:
        _CONSOLE_OVERLAY.pop(field, None)
    setattr(get_settings(), field, getattr(Settings(), field))


def replace_console_overrides(fields: set[str] | frozenset[str], values: dict[str, Any]) -> None:
    """Make ``values`` the overlay for ``fields`` (one owner's whole set, e.g. every
    model role at startup): a field of ``fields`` absent from ``values`` is cleared."""
    for field in values:
        if field not in fields:
            raise KeyError(field)
    for field in fields:
        if field in values:
            set_console_override(field, values[field])
        elif field in console_overrides():
            clear_console_override(field)


def reset_console_overrides_for_tests() -> bool:
    """Empty the overlay (the suite's per-test isolation); True if it held anything."""
    with _OVERLAY_LOCK:
        held = bool(_CONSOLE_OVERLAY)
        _CONSOLE_OVERLAY.clear()
    return held


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    for field, value in console_overrides().items():
        setattr(settings, field, value)
    return settings
