"""Idempotent AgentCore bootstrap.

Reads the CDK stack outputs, ensures the shared AgentCore resources (registry,
memory, Gateway, Transaction Search) exist, and writes the resulting
identifiers into ``config/launchpad.yaml``. Policy resources are not part of
this flow.

Every ``ensure_*`` function is single-purpose and create-if-missing by
name so later phases can add shared resources without touching existing
behaviour. Policy resources are deliberately operator-managed through
Governance, not part of environment bootstrap.
"""

import logging
import secrets
import string
import time
from copy import deepcopy
from typing import Any

import yaml
from botocore.exceptions import ClientError

from app.core.config import CONFIG_FILE, get_settings
from app.services.memory_strategies import (
    DEFAULT_STRATEGIES,
    missing_strategies,
    strategy_name,
)
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

STACK_NAME = "launchpad-base"
REGISTRY_NAME = "launchpad-registry"
REGISTRY_ACCESS_DENIED_REASON = (
    "Agent Registry access is denied by this account; Registry features are disabled"
)
MEMORY_NAME = "launchpad_memory"  # AgentCore memory names disallow hyphens
MEMORY_EVENT_EXPIRY_DAYS = 30

DEMO_USERS = [
    {"username": "admin", "email": "admin@launchpad.local", "group": "platform-admin"},
    {"username": "demo", "email": "demo@launchpad.local", "group": "hr-analyst"},
]

# Demo usernames from earlier releases that bootstrap actively removes. Never
# widen this beyond known ex-demo users: shadow-bridge users (policy_identity)
# and operator-created users live in the same pool.
LEGACY_DEMO_USERS = ("river",)


def _client(service: str, region: str):
    # Hub bootstrap targets an explicit region because it *writes* the resource
    # map a workspace context later reads — it cannot resolve one from settings.
    # Account is unknown here, hence "" — ambient credentials decide it.
    return WorkspaceContext(account_id="", region=region).client(service)


def get_stack_outputs(region: str, stack_name: str = STACK_NAME) -> dict[str, str]:
    """CDK CfnOutputs as a flat dict; raises if the stack is absent."""
    cfn = _client("cloudformation", region)
    stacks = cfn.describe_stacks(StackName=stack_name)["Stacks"]
    return {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", [])}


def ensure_registry(
    control: Any, name: str = REGISTRY_NAME
) -> tuple[dict[str, str] | None, bool]:
    """Return ({id, arn}, created), or (None, False) when account policy denies Registry."""
    try:
        paginator_items: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            kwargs = {"maxResults": 100} | ({"nextToken": token} if token else {})
            page = control.list_registries(**kwargs)
            paginator_items.extend(page.get("registries", []))
            token = page.get("nextToken")
            if not token:
                break
        for reg in paginator_items:
            if reg.get("name") == name:
                return {"id": reg["registryId"], "arn": reg["registryArn"]}, False
        created = control.create_registry(
            name=name,
            description="AgentCore Launchpad asset catalog (agents / MCP tools / skills)",
        )
        # CreateRegistry returns only the ARN; the id is its final path segment.
        arn = created["registryArn"]
        return {"id": arn.split("/")[-1], "arn": arn}, True
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in {"AccessDenied", "AccessDeniedException"}:
            return None, False
        raise


def ensure_memory(
    control: Any,
    name: str = MEMORY_NAME,
    execution_role_arn: str | None = None,
    wait: bool = True,
    timeout_s: int = 300,
    description: str | None = None,
    tags: dict[str, str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return ({id, arn, strategies_added}, created).

    Creates short-term event storage plus the platform's four long-term
    strategies (semantic facts, user preferences, per-session summaries and
    episodes with reflections — ``memory_strategies.DEFAULT_STRATEGIES``). An
    existing memory is reused, and any catalog strategy it lacks is added in
    place through ``UpdateMemory`` so a memory bootstrapped before a strategy
    joined the catalog converges on the same layout; ``strategies_added`` names
    what this run had to add (empty when nothing changed).

    ``description`` applies to a memory this call creates. ``tags``: an isolated
    project's memory (``project_memory``) passes the project's ``launchpad:*`` tags;
    None is the workspace memory, tagged as shared infrastructure (cost-tags design
    §1.2, ``launchpad:project=shared``). A reused memory is tagged the same way,
    best-effort, so one bootstrapped before cost tags catches up.
    """
    from app.services.project_telemetry import shared_tags

    resource_tags = dict(tags) if tags else shared_tags()
    memories: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kwargs = {"maxResults": 100} | ({"nextToken": token} if token else {})
        page = control.list_memories(**kwargs)
        memories.extend(page.get("memories", []))
        token = page.get("nextToken")
        if not token:
            break
    for mem in memories:
        mem_id = mem.get("id") or mem.get("memoryId")
        if mem_id and mem_id.startswith(f"{name}-"):
            added = _ensure_memory_strategies(control, mem_id, wait=wait, timeout_s=timeout_s)
            try:
                control.tag_resource(resourceArn=mem["arn"], tags=resource_tags)
            except Exception as exc:  # noqa: BLE001 — attribution never fails a bootstrap
                logger.warning("TagResource on memory %s failed: %s", mem_id, exc)
            return {"id": mem_id, "arn": mem["arn"], "strategies_added": added}, False

    params: dict[str, Any] = {
        "name": name,
        "description": description
        or "Launchpad shared memory — short-term events + long-term strategies",
        "eventExpiryDuration": MEMORY_EVENT_EXPIRY_DAYS,
        "memoryStrategies": [deepcopy(entry) for entry in DEFAULT_STRATEGIES],
    }
    if execution_role_arn:
        params["memoryExecutionRoleArn"] = execution_role_arn
    params["tags"] = resource_tags
    created = control.create_memory(**params)["memory"]
    mem_id, arn = created["id"], created["arn"]
    if wait:
        _wait_memory_active(control, mem_id, timeout_s=timeout_s)
    return {"id": mem_id, "arn": arn, "strategies_added": []}, True


def _ensure_memory_strategies(
    control: Any, memory_id: str, wait: bool = True, timeout_s: int = 300
) -> list[str]:
    """Add the catalog strategies an existing memory lacks; return their names.

    ``UpdateMemory`` with ``memoryStrategies.addMemoryStrategies`` is additive —
    existing strategies, the description, expiry and execution role are all left
    untouched (only ``namespaceKeys`` would be replaced wholesale, and it is
    never sent). The memory reports UPDATING while the new strategies build, so
    the same ACTIVE wait as creation applies.
    """
    memory = control.get_memory(memoryId=memory_id)["memory"]
    missing = missing_strategies(list(memory.get("strategies") or []))
    if not missing:
        return []
    control.update_memory(
        memoryId=memory_id,
        memoryStrategies={"addMemoryStrategies": [deepcopy(entry) for entry in missing]},
    )
    if wait:
        _wait_memory_active(control, memory_id, timeout_s=timeout_s)
    return [strategy_name(entry) for entry in missing]


def _wait_memory_active(control: Any, memory_id: str, timeout_s: int = 300) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        status = control.get_memory(memoryId=memory_id)["memory"]["status"]
        if status == "ACTIVE":
            return
        if status == "FAILED":
            raise RuntimeError(f"memory {memory_id} entered FAILED state")
        # Deliberate polling interval; the surrounding loop owns the deadline.
        time.sleep(10)  # nosemgrep: arbitrary-sleep
    raise TimeoutError(f"memory {memory_id} not ACTIVE after {timeout_s}s")


def generate_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    pw = [
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.digits),
    ]
    pw += [secrets.choice(alphabet) for _ in range(length - len(pw))]
    return "".join(pw)


def _user_attributes(user: dict[str, Any]) -> dict[str, str]:
    return {
        str(attr.get("Name")): str(attr.get("Value"))
        for attr in (user.get("UserAttributes") or user.get("Attributes") or [])
        if attr.get("Name") and attr.get("Value") is not None
    }


def _delete_legacy_demo_users(cognito: Any, user_pool_id: str) -> None:
    """Remove ex-demo users (rename migrations) — never shadow-bridge users."""
    from app.services.policy_identity import SHADOW_MARKER

    for username in LEGACY_DEMO_USERS:
        try:
            user = cognito.admin_get_user(UserPoolId=user_pool_id, Username=username)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "UserNotFoundException":
                continue
            raise
        if _user_attributes(user).get("preferred_username") == SHADOW_MARKER:
            # A console-identity shadow user owns this name now; leave it alone.
            continue
        cognito.admin_delete_user(UserPoolId=user_pool_id, Username=username)


def ensure_demo_user_passwords(
    cognito: Any, user_pool_id: str, existing: dict[str, Any] | None = None
) -> tuple[dict[str, str], bool]:
    """Provision demo users: get-or-create, set permanent passwords, drop legacy.

    Users are created when missing (the prewarmed-account path where CDK is
    skipped), legacy demo usernames are deleted unless they carry the
    policy-identity shadow marker, and the returned passwords map is rebuilt
    from DEMO_USERS only so stale legacy entries drop out of the config.

    Returns ({username: password}, changed). Existing known passwords are kept.
    """
    existing = existing or {}
    passwords: dict[str, str] = {}
    changed = False
    for spec in DEMO_USERS:
        username = spec["username"]
        try:
            user = cognito.admin_get_user(UserPoolId=user_pool_id, Username=username)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "UserNotFoundException":
                raise
            cognito.admin_create_user(
                UserPoolId=user_pool_id,
                Username=username,
                MessageAction="SUPPRESS",
                UserAttributes=[
                    {
                        "Name": "email",
                        "Value": spec.get("email") or f"{username}@launchpad.local",
                    },
                    {"Name": "email_verified", "Value": "true"},
                ],
            )
            cognito.admin_add_user_to_group(
                UserPoolId=user_pool_id,
                Username=username,
                GroupName=spec["group"],
            )
            user = {"UserStatus": "FORCE_CHANGE_PASSWORD"}
        known = existing.get(username)
        if user["UserStatus"] == "CONFIRMED" and known:
            passwords[username] = str(known)
            continue
        password = str(known) if known else generate_password()
        cognito.admin_set_user_password(
            UserPoolId=user_pool_id,
            Username=username,
            Password=password,
            Permanent=True,
        )
        passwords[username] = password
        changed = True

    _delete_legacy_demo_users(cognito, user_pool_id)

    if set(existing) - set(passwords):
        changed = True  # a stale legacy key drops out of config on the next write
    return passwords, changed


def load_config() -> dict[str, Any]:
    if CONFIG_FILE.is_file():
        data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    return {}


def merge_config(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge update into base (update wins; nested dicts merged)."""
    merged = dict(base)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


def write_config(
    update: dict[str, Any], replace: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Deep-merge ``update`` into the config; ``replace`` keys are set wholesale.

    ``replace`` exists for maps whose stale entries must drop out (e.g. the
    ``demo_users.passwords`` map after a legacy demo user is deleted) — a deep
    merge would resurrect them from the file.
    """
    merged = merge_config(load_config(), update)
    for key, value in (replace or {}).items():
        merged[key] = value
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(
        "# Generated by scripts/bootstrap.py — do not commit (gitignored).\n"
        + yaml.safe_dump(merged, sort_keys=True, allow_unicode=True),
        encoding="utf-8",
    )
    return merged


def ensure_skill_lab(
    account_id: str, region: str, resources: dict[str, Any]
) -> dict[str, str]:
    """Skill Lab exec worker (role + image + runtime) and the host venv.

    Returns the `skill_lab_worker_*` resource keys plus `python` (the venv
    interpreter — host state, not a resource key)."""
    from app.skill_lab import infra as skill_lab_infra
    from app.skill_lab import venv

    def log(msg: str) -> None:
        print(f"  [skill-lab] {msg}", flush=True)

    workspace = WorkspaceContext(
        account_id=account_id, region=region, resources=resources
    )
    skill_lab_resources = skill_lab_infra.ensure_skill_lab_worker(
        workspace, workspace.id, log=log
    )
    venv.update(install=True, log=log)
    return {**skill_lab_resources, "python": venv.interpreter()}


def run_bootstrap(region: str | None = None) -> dict[str, Any]:
    """Full bootstrap pass. Returns a summary of what was created vs reused."""
    region = region or get_settings().region
    outputs = get_stack_outputs(region)
    control = _client("bedrock-agentcore-control", region)
    registry_control = _client("agent-registry-control", region)
    cognito = _client("cognito-idp", region)
    sts = _client("sts", region)

    account_id = sts.get_caller_identity()["Account"]
    registry, registry_created = ensure_registry(registry_control)
    registry_summary = {
        "available": registry is not None,
        "id": registry["id"] if registry else "",
        "arn": registry["arn"] if registry else "",
        "created": registry_created,
        "reason": None if registry else REGISTRY_ACCESS_DENIED_REASON,
    }
    memory, memory_created = ensure_memory(
        control, execution_role_arn=outputs.get("AgentExecutionRoleArn")
    )
    existing_pw = (load_config().get("demo_users") or {}).get("passwords", {})
    passwords, pw_changed = ensure_demo_user_passwords(
        cognito, outputs["UserPoolId"], existing_pw
    )

    config = write_config(
        {
            "account_id": account_id,
            "region": region,
            "resources": {
                "artifacts_bucket": outputs["ArtifactsBucketName"],
                # the session output folder's bucket (agent-files); absent on stacks
                # predating it — `make bootstrap` then updates the stack (the output is in
                # scripts/bootstrap.py REQUIRED_OUTPUTS), and until it does the toggle is
                # refused (`storage.agent_files_unavailable`)
                "agent_files_bucket": outputs.get("AgentFilesBucketName", ""),
                "ecr_repo": outputs["EcrRepoName"],
                "ecr_repo_uri": outputs["EcrRepoUri"],
                "codebuild_project": outputs["CodeBuildProjectName"],
                "user_pool_id": outputs["UserPoolId"],
                "user_pool_client_id": outputs["UserPoolClientId"],
                "execution_role_arn": outputs["AgentExecutionRoleArn"],
                # Empty values deliberately replace stale identifiers after an
                # account policy starts denying Registry.
                "registry_id": registry_summary["id"],
                "registry_arn": registry_summary["arn"],
                "registry_unavailable_reason": registry_summary["reason"] or "",
                "memory_id": memory["id"],
                "memory_arn": memory["arn"],
                # build-tools layer (phase 6+); absent on stacks predating it
                "hr_lambda_arn": outputs.get("HrLambdaArn", ""),
                "office_facts_api_url": outputs.get("OfficeFactsApiUrl", ""),
                "office_facts_api_key_id": outputs.get("OfficeFactsApiKeyId", ""),
                "gateway_role_arn": outputs.get("GatewayRoleArn", ""),
                "m2m_client_id": outputs.get("M2MClientId", ""),
                # managed KB layer; absent on stacks predating it
                "kb_role_arn": outputs.get("KbRoleArn", ""),
                # the console's S3 Files creation (storage-mounts §7); absent on
                # stacks predating it — `make bootstrap` then updates the stack
                "s3files_sync_role_arn": outputs.get("S3FilesSyncRoleArn", ""),
            },
        },
        replace={"demo_users": {"passwords": passwords}},
    )

    gateway_summary = None
    observability_summary = None
    if outputs.get("GatewayRoleArn"):
        from app.services.gateway_bootstrap import run_gateway_bootstrap

        gateway_summary = run_gateway_bootstrap(
            control, _client("apigateway", region), config, cognito_client=cognito
        )
        write_config(
            {
                "resources": {
                    "gateway_id": gateway_summary["gateway"]["id"],
                    "gateway_arn": gateway_summary["gateway"]["arn"],
                    "gateway_url": gateway_summary["gateway"]["url"],
                    "api_key_provider_arn": gateway_summary["api_key_provider"]["arn"],
                    "oauth_provider_arn": gateway_summary["oauth_provider"]["arn"],
                }
            }
        )
        # Transaction Search is shared observability infrastructure. Keep it
        # bootstrapped independently from operator-managed Policy resources.
        # X-Ray needs a Logs resource policy on aws/spans first, or a fresh
        # account/region refuses the destination update with AccessDenied.
        from app.services.policy_bootstrap import (
            ensure_spans_resource_policy,
            ensure_transaction_search,
        )

        ensure_spans_resource_policy(_client("logs", region), account_id, region)
        observability_summary = ensure_transaction_search(_client("xray", region))

    # Skill Lab exec worker (vendored SkillOpt): role + content-addressed image
    # + runtime, plus the dedicated host venv the vendored CLIs run in. The
    # first run includes a CodeBuild image build (~10 min); later runs are a
    # tag lookup.
    skill_lab_summary = ensure_skill_lab(
        account_id, region, dict(config.get("resources") or {})
    )
    write_config(
        {"resources": {k: v for k, v in skill_lab_summary.items() if k != "python"}}
    )

    return {
        "skill_lab": skill_lab_summary,
        "account_id": account_id,
        "region": region,
        "registry": registry_summary,
        "memory": {**memory, "created": memory_created},
        "gateway": gateway_summary,
        "observability": observability_summary,
        "demo_passwords_set": pw_changed,
        "stack_outputs": outputs,
    }
