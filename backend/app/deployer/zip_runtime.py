"""Runtime zip fast path (Strands / Studio agents).

    generate  → render the Strands template from the AgentSpec
    package   → pip install (ARM64 wheels) → zip → S3 artifacts bucket
    provision → reuse the shared execution role
    deploy    → CreateAgentRuntime + poll READY (5–15 min tolerated)
    register  → create/refresh the A2A registry record (auto-submit)

Package/deploy internals adapted from agentcore_eva_opt backend/app/deployer.py
(github.com/xiehust/agentcore_eva_opt); reworked to use the shared CDK bucket
and role instead of per-agent resources.
"""

import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import current_project
from app.core.runtime_target import TARGET_PYTHON, pip_platform_args, uv_platform
from app.deployer import model_profile
from app.deployer.environment import runtime_environment
from app.deployer.filesystem import filesystem_configurations, runtime_update_mounts
from app.deployer.mounts import describe as describe_mounts
from app.deployer.mounts import published_mount_paths, with_mounts_env, with_prompt_note
from app.deployer.network import describe as describe_network
from app.deployer.network import spec_vpc
from app.deployer.pipeline import StageContext, StageResult, register_method
from app.deployer.return_url import RETURN_URL_WARNING, register_return_url_stage
from app.deployer.runtime_config import runtime_config_kwargs
from app.models.ledger import Agent, Job
from app.schemas.agent import AgentSpec
from app.schemas.requirements import assert_safe_requirement_lines, reresolve_inputs, resolve_pins
from app.schemas.strands_builder import STRANDS_TOOLS_REQUIREMENT
from app.services import agent_iam, cost_tags, delegation, project_storage, skill_paths
from app.services import context_layer as context_layer_service
from app.services import inbound_auth as inbound_auth_service
from app.services.agentcore import runtime as rt
from app.services.agentcore.client import control_client
from app.services.harness_convert import refresh_no_bundle_client
from app.services.requirements_txt import (
    RESOLVE_FIX_HINTS,
    conflicting_requirements,
    summarize_resolver_failure,
)
from app.services.skill_ingest import SKILL_BUNDLE_MAX_BYTES, SKILL_NAME_RE
from app.services.workspace import WorkspaceContext
from app.templates import agent_context_support
from app.templates.strands_agent import base_requirements, render_main_py
from app.templates.strands_agent.builder import custom_tool_files, custom_tool_requirements


def sanitize_runtime_name(name: str) -> str:
    """Runtime names must be alphanumeric/underscore; suffix keeps them unique.

    The base is shared with the execution role's workload-identity scope
    (``agent_iam.own_workload_identity_arn``), which pins the 6-hex suffix
    length — change both together."""
    return f"{agent_iam.runtime_name_base(name)}_{uuid.uuid4().hex[:6]}"


# The deploy target: AgentCore Runtime zips run ARM64 on Python 3.13. The
# manylinux level (default manylinux_2_28 — AL2023/glibc 2.34, measured
# 2026-09-18) is defined once in app/core/runtime_target.py because the resolve
# and the install must agree — resolving for this host and installing for
# aarch64 would produce a lock that does not match the artifact.

LOCK_FILENAME = "requirements.lock"

_LOCK_FAILED = "could not resolve the requirements into a hashed lockfile"


class LockResolveError(RuntimeError):
    """The hashed-lock compile failed. ``raw`` is the resolver's own output.

    Still a ``RuntimeError`` with the same message as before, so byoc's use of
    ``_compile_lock`` and every caller matching on the text are unaffected; the
    subclass only lets ``build_agent_zip`` tell a lock failure (which a conversion
    twin may heal) from a failed install (which it never does).
    """

    def __init__(self, message: str, raw: str) -> None:
        super().__init__(message)
        self.raw = raw


def _compile_lock(
    requirements: list[str],
    build_dir: Path,
    compile_runner: Callable[..., Any],
    python_version: str | None = None,
    cpu_architecture: str = "ARM64",
) -> Path:
    """Resolve the declared requirements into a fully hashed lockfile.

    Without this, a build installs whatever the index serves at the moment it runs
    — including for the platform's own ranged pins — so nothing about an artifact
    is reproducible and there is no record of what went into it.

    Ignore host uv configuration: backend dependency overrides must not change
    the agent's dependency metadata or produce a lock pip cannot install.

    Deliberately no fallback: if the resolve fails, the stage fails. A supply-chain
    control that silently reverts to the unchecked install is decoration.
    """
    assert_safe_requirement_lines(requirements)
    declared = build_dir / "requirements.in"
    lock = build_dir / LOCK_FILENAME
    declared.write_text("\n".join(requirements) + "\n", encoding="utf-8")
    proc = compile_runner(
        [
            "uv", "pip", "compile", str(declared), "--no-config",
            "--generate-hashes", "--quiet",
            "--python-version", python_version or TARGET_PYTHON,
            "--python-platform", uv_platform(cpu_architecture),
            # The install below is binary-only. Resolve from that same artifact
            # set, or uv can lock an sdist-only release that pip then cannot
            # install for the Runtime's ARM64 binary-only target.
            "--only-binary=:all:",
            "-o", str(lock),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raw = proc.stderr or proc.stdout or ""
        raise LockResolveError(
            f"{_LOCK_FAILED}: "
            + summarize_resolver_failure(
                raw,
                python_version=python_version or TARGET_PYTHON,
                hints=RESOLVE_FIX_HINTS,
                cpu_architecture=cpu_architecture,
            ),
            raw,
        )
    return lock


def build_zip(
    code: str,
    requirements: list[str],
    build_dir: Path,
    pip_runner: Callable[..., Any] = subprocess.run,
    on_pkg_ready: Callable[[Path], None] | None = None,
    compile_runner: Callable[..., Any] | None = None,
    on_lock_ready: Callable[[int], None] | None = None,
) -> Path:
    """Resolve → lock → hash-verified install → zip.

    ``on_pkg_ready`` is invoked with the assembled package directory after the
    entrypoint is written but before zipping — the hook used to stage bundle
    files and Skill snapshots (the recursive walk below picks them up).
    ``on_lock_ready`` receives the number of locked packages, for the job log.
    """
    if build_dir.exists():
        shutil.rmtree(build_dir)
    pkg_dir = build_dir / "pkg"
    pkg_dir.mkdir(parents=True)

    lock = _compile_lock(requirements, build_dir, compile_runner or pip_runner)
    locked_lines = [
        line for line in lock.read_text(encoding="utf-8").splitlines()
        if "==" in line and not line.lstrip().startswith("#")
    ]
    if on_lock_ready is not None:
        on_lock_ready(len(locked_lines))

    proc = pip_runner(
        [
            sys.executable, "-m", "pip", "install",
            # --require-hashes: every artifact must match the lock, so a
            # compromised or re-uploaded distribution fails the build instead of
            # shipping.
            # uv already resolved the full target graph. pip would re-evaluate
            # dependency markers against the build host despite the target flags.
            "--no-deps", "--require-hashes", "-r", str(lock),
            "-t", str(pkg_dir),
            *pip_platform_args(),
            "--only-binary=:all:",
            "--python-version", TARGET_PYTHON,
            "--quiet",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "pip install of the locked requirements failed: "
            + summarize_resolver_failure(proc.stderr or "", hints=RESOLVE_FIX_HINTS)
        )

    (pkg_dir / "main.py").write_text(code, encoding="utf-8")
    (pkg_dir / "requirements.txt").write_text("\n".join(requirements) + "\n", encoding="utf-8")
    # The lock ships inside the artifact: what is deployed carries the exact
    # record of what it was built from.
    (pkg_dir / LOCK_FILENAME).write_text(lock.read_text(encoding="utf-8"), encoding="utf-8")

    if on_pkg_ready is not None:
        on_pkg_ready(pkg_dir)

    zip_path = build_dir / "deployment_package.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(pkg_dir):
            for name in files:
                if name.endswith(".pyc") or "__pycache__" in root:
                    continue
                full = Path(root) / name
                zf.write(full, full.relative_to(pkg_dir))
    return zip_path


# Studio's generated code references skills as os.path.join(_skills_dir, "<name>");
# the runtime resolves that to Path(__file__).parent/"skills"/<name>.
_SKILL_REF_RE = re.compile(r'os\.path\.join\(\s*_skills_dir\s*,\s*"([a-z0-9-]+)"\s*\)')
_SKILL_BUNDLE_MAX_BYTES = SKILL_BUNDLE_MAX_BYTES  # shared with the ingest producer


def extract_skill_names(code: str) -> list[str]:
    """Studio skill names the generated code references — unique, source order."""
    names: list[str] = []
    for name in _SKILL_REF_RE.findall(code):
        if name not in names:
            names.append(name)
    return names


def _skill_files(
    path: str, workspace: WorkspaceContext, log: Callable[[str], None]
) -> skill_paths.SkillFiles | None:
    """The one Skill ``path`` names, or None with a log line. The save and the start of the
    job refuse a bad path; whatever else gets here is not read (`skill_paths`)."""
    try:
        files = skill_paths.parse(path, (workspace.resources or {}).get("artifacts_bucket"))
    except AppError:
        files = None
    if files is None:
        log("a skill path does not name the files of one skill — skipped")
    return files


def _approved_skill_paths(
    workspace: WorkspaceContext, log: Callable[[str], None], project_id: str | None = None
) -> dict[str, str]:
    """{skill name → s3 prefix uri} for every APPROVED AGENT_SKILLS record the project
    (default: the current one) may use."""
    try:
        from app.services.registry_console import attachable_records

        records = attachable_records(workspace).get("skills", [])
        with SessionLocal() as db:
            foreign = skill_paths.foreign_record_ids(
                db, workspace.id, project_id or current_project())
        return {s["name"]: s["path"] for s in records if s.get("record_id") not in foreign}
    except Exception as exc:  # registry lookup must never break a deploy
        log(f"skill registry lookup failed ({type(exc).__name__}) — skills skipped")
        return {}


def _download_skill_prefix(
    s3_client: Any,
    bucket: str,
    prefix: str,
    dest: Path,
    name: str,
    log: Callable[[str], None],
) -> tuple[int, int]:
    """Download every object under s3://bucket/prefix into dest/, preserving the
    relative path. Returns (file_count, byte_count); skips the whole skill when
    its cumulative size exceeds the per-skill cap."""
    objects: list[dict] = []
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects.extend(page.get("Contents", []))
    total = sum(obj.get("Size", 0) for obj in objects)
    if total > _SKILL_BUNDLE_MAX_BYTES:
        log(f"skill '{name}' is {total / 1e6:.1f}MB — exceeds 50MB cap, skipped")
        return 0, 0
    dest_root = dest.resolve()
    count = 0
    for obj in objects:
        key = obj["Key"]
        rel = key[len(prefix):].lstrip("/") if key.startswith(prefix) else key
        if not rel or key.endswith("/"):
            continue
        target = (dest / rel).resolve()
        if not str(target).startswith(str(dest_root) + os.sep):
            log(f"skill '{name}' object '{key}' escapes bundle dir — skipped")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        s3_client.download_file(bucket, key, str(target))
        count += 1
    return count, total


def bundle_skills(
    spec: AgentSpec,
    code: str,
    pkg_dir: Path,
    log: Callable[[str], None],
    workspace: WorkspaceContext,
    *,
    skill_records: dict[str, str] | None = None,
    s3_client: Any = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Bundle the Skills owned by this artifact into ``pkg_dir/skills/{name}/``.

    Studio remains code-reference-driven. Platform-generated zip runtimes use
    the explicit ``spec.skills`` prefixes selected in the wizard. Converted
    Harness bundles keep their exported request-time fetcher and therefore do
    not receive a second package-time snapshot. Any Skill issue logs + skips.
    """
    if spec.method == "studio":
        return bundle_skills_into(
            code, pkg_dir, log, workspace, skill_records=skill_records, s3_client=s3_client,
            project_id=project_id,
        )
    if spec.method == "zip_runtime" and spec.code_bundle is None:
        return bundle_skill_paths_into(
            spec.skills, pkg_dir, log, workspace, s3_client=s3_client
        )
    return {"bundled": [], "files": 0, "bytes": 0}


def bundle_skills_into(
    code: str,
    dest_parent: Path,
    log: Callable[[str], None],
    workspace: WorkspaceContext,
    *,
    skill_records: dict[str, str] | None = None,
    s3_client: Any = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Method-agnostic core of ``bundle_skills``: download every APPROVED skill
    referenced by ``code`` into ``dest_parent/skills/{name}/``, where the canvas
    code of a Studio agent resolves them (``Path(__file__).parent/"skills"``).
    Any skill issue logs + skips — never raises."""
    names = extract_skill_names(code)
    if not names:
        return {"bundled": [], "files": 0, "bytes": 0}
    if skill_records is None:
        skill_records = _approved_skill_paths(workspace, log, project_id)
    pairs: list[tuple[str, str]] = []
    for name in names:
        path = skill_records.get(name)
        if not path:
            log(f"skill '{name}' not found in registry — skipped")
            continue
        pairs.append((name, path))
    return _download_named_skills(pairs, dest_parent, log, workspace, s3_client=s3_client)


def bundle_skill_paths_into(
    paths: list[str],
    dest_parent: Path,
    log: Callable[[str], None],
    workspace: WorkspaceContext,
    *,
    s3_client: Any = None,
) -> dict[str, Any]:
    """``spec.skills`` consumer: download each explicit
    ``s3://bucket/…/{name}/`` prefix into ``dest_parent/skills/{name}/``. Used by
    generated zip and container artifacts; no registry lookup, no code parsing, and
    the same log-and-skip posture as ``bundle_skills_into``."""
    pairs: list[tuple[str, str]] = []
    for raw_path in paths:
        path = raw_path.strip()
        if not path or (files := _skill_files(path, workspace, log)) is None:
            continue
        if SKILL_NAME_RE.fullmatch(files.name) is None:
            log(f"skill path has invalid name '{files.name}' — skipped")
            continue
        pairs.append((files.name, path))
    return _download_named_skills(pairs, dest_parent, log, workspace, s3_client=s3_client)


def _download_named_skills(
    pairs: list[tuple[str, str]],
    dest_parent: Path,
    log: Callable[[str], None],
    workspace: WorkspaceContext,
    *,
    s3_client: Any = None,
) -> dict[str, Any]:
    """Download each (name, s3 prefix uri) into dest_parent/skills/{name}/."""
    if not pairs:
        return {"bundled": [], "files": 0, "bytes": 0}
    if s3_client is None:
        s3_client = workspace.client("s3")

    bundled: list[str] = []
    total_files = 0
    total_bytes = 0
    for name, path in pairs:
        # the directory name: every caller passes a registry name, but `name` is
        # joined into a path that a failure rmtree()s, so it is checked here too
        if SKILL_NAME_RE.fullmatch(name) is None:
            log(f"skill name '{name[:80]}' is not a valid skill name — skipped")
            continue
        source = _skill_files(path, workspace, log)
        if source is None:
            continue
        bucket, prefix = workspace.resources["artifacts_bucket"], source.prefix
        dest = dest_parent / "skills" / name
        try:
            files, size = _download_skill_prefix(s3_client, bucket, prefix, dest, name, log)
        except Exception as exc:  # a bad skill can't sink the whole deploy
            log(f"skill '{name}' download failed ({type(exc).__name__}) — skipped")
            shutil.rmtree(dest, ignore_errors=True)
            continue
        if files == 0:
            shutil.rmtree(dest, ignore_errors=True)
            continue
        bundled.append(name)
        total_files += files
        total_bytes += size

    if bundled:
        log(
            f"skills bundled: {', '.join(bundled)} "
            f"({total_files} files, {total_bytes / 1024:.1f} KB)"
        )
    return {"bundled": bundled, "files": total_files, "bytes": total_bytes}


def _generate_code(spec: AgentSpec) -> tuple[str, str]:
    """(code, source label) — studio artifacts arrive pre-generated."""
    if spec.code_bundle:
        # harness conversion: the bundle's main.py is already the entrypoint
        # (config-bundle contract grafted at convert time)
        return spec.code_bundle["main.py"], "harness export bundle"
    if spec.method == "studio":
        from app.services.studio_agents import require_code
        from app.templates.studio_agent import adapt_studio_code

        require_code(spec)  # never the generic template below in its place
        return adapt_studio_code(spec.code or ""), "studio artifact (adapted)"
    if spec.protocol == "a2a":
        from app.templates.strands_a2a_agent import render_a2a_main_py

        # the A2A card's description is cut from the prompt's head, so its BYO
        # mounts reach it through LAUNCHPAD_MOUNTS only
        return render_a2a_main_py(spec), "strands A2A template"
    # the generated agent is told its BYO mounts (storage-mounts §3.2)
    return render_main_py(with_prompt_note(spec)), "strands template"


def write_custom_tool_files(spec: AgentSpec, pkg_dir: Path) -> int:
    """strands-builder SB-3: each custom tool's source next to main.py
    (``custom_tools/<name>.py``), where the generated code loads it from."""
    files = custom_tool_files(spec)
    for rel, content in files.items():
        dest = pkg_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    return len(files)


def write_bundle_files(spec: AgentSpec, pkg_dir: Path) -> int:
    """Drop a code_bundle's non-entrypoint files into the package dir."""
    written = 0
    for rel, content in (spec.code_bundle or {}).items():
        if rel == "main.py":
            continue  # build_zip already wrote the entrypoint
        if rel == "mcp_client/client.py":
            # A twin's stored client.py is frozen at conversion time; keep its
            # Launchpad MCPClient subclass current with the Strands this build pins.
            content = refresh_no_bundle_client(content)
        dest = pkg_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        written += 1
    return written


STUDIO_EXTRA_REQUIREMENTS = [
    # the stored canvas code imports the strands_tools catalog (calculator, file_read,
    # file_write, shell, current_time, http_request, editor, retrieve). Pinned: left
    # open it resolved strands-agents-tools 0.9.0 (2026-11-04), which removed
    # calculator, current_time and others, so a studio rebuild failed at import.
    STRANDS_TOOLS_REQUIREMENT,
]

# Carries `openai` + `aws-bedrock-token-generator`, which the template's
# OpenAIResponsesModel(bedrock_mantle_config=...) branch needs. Emitted as its
# own line next to the base strands-agents[otel] pin — pip intersects both specs
# for the same project, and this is the shape the canvas publish path produces.
#
# The floor is NOT the base pin's >=1.0: the `openai.gpt-5.*` → /openai/v1
# base-path split that the default Mantle model needs landed in 1.46, and
# `bedrock_mantle_config` is a keyword argument, so an older resolution would
# fail at first invoke instead of at package time. The base pin (1.68.0) is the
# verified SDK; this floor only has to stay below it.
#
# `openai` is named again on purpose. The extra only asks for >=1.68, but
# strands' openai_responses module imports `openai` 2.x APIs at module scope, so
# a resolver that settles on 1.x would package cleanly and ImportError at
# container start. Today pip picks 2.x anyway; this makes that deterministic
# rather than a property of when the zip happened to be built.
MANTLE_EXTRA_REQUIREMENTS = ["strands-agents[openai]>=1.47,<2", "openai>=2,<3"]

# strands-builder SB-2 model providers, on top of the Bedrock base set: the
# Anthropic Messages API client, or (LiteLLM gateway = OpenAI chat-completions
# proxy) the same openai pair Mantle uses.
PROVIDER_EXTRA_REQUIREMENTS = {
    "anthropic": ["strands-agents[anthropic]>=1.47,<2"],
    "litellm": MANTLE_EXTRA_REQUIREMENTS,
}


def platform_requirements(
    method: str, model_source: str, protocol: str = "http", strands_tools: bool = False,
    model_provider: str | None = None, agent_context: bool = False, strands_harness: bool = False,
) -> list[str]:
    """Every requirement the package stage adds on top of `spec.requirements`.

    The one source of truth for the platform's own half of the install set, shared
    by two consumers that MUST agree:

    * `_method_requirements` below, which feeds the hashed lockfile, and
    * `resolve_pins` (`app/schemas/requirements.py`), which needs these entries in
      its compile input so a pin it produces is one this lockfile can satisfy.

    Resolving a spec requirement without them pins it against a different
    dependency graph than the build uses — see the docstring there for the
    `mcp==2.0.0` failure that motivates the sharing.

    Takes the three fields it reads as scalars rather than an `AgentSpec`, because
    every caller that needs pinning is holding *unpinned* requirements and so
    cannot construct one (`AgentSpec` validates `requirements` are pinned).

    ``strands_tools``: the spec selected curated ``strands-agents-tools``
    (strands-builder SB-1) — the pinned package joins either Strands base set.
    ``model_provider``: the SB-2 provider kind (``anthropic`` / ``litellm``), whose
    client package joins the HTTP base set.
    ``agent_context``: the spec binds an Agent Context — the in-process SigV4 MCP
    client (``agent_context_support.STRANDS_REQUIREMENT``) joins the HTTP base set.
    """
    tools_extra = [STRANDS_TOOLS_REQUIREMENT] if strands_tools else []
    if strands_harness:
        tools_extra.append("strands-harness==0.8.0")
    if agent_context and protocol == "http" and method != "studio":
        tools_extra = [*tools_extra, agent_context_support.STRANDS_REQUIREMENT]
    if protocol == "a2a":
        from app.templates.strands_a2a_agent import a2a_base_requirements

        return a2a_base_requirements() + tools_extra
    if method == "studio":
        # The canvas baked the model into its code and knew which providers its
        # nodes use, so it supplies its own extras via spec.requirements;
        # spec.model_source is inert for studio specs.
        extra = STUDIO_EXTRA_REQUIREMENTS
    elif model_source == "mantle":
        extra = MANTLE_EXTRA_REQUIREMENTS
    else:
        extra = []
    if model_provider:
        extra = [*extra, *PROVIDER_EXTRA_REQUIREMENTS[model_provider]]
    return base_requirements() + extra + tools_extra


def _spec_platform_requirements(spec: AgentSpec) -> list[str]:
    """``platform_requirements`` for a whole spec (SB-1 tools, SB-2 provider)."""
    return platform_requirements(
        spec.method, spec.model_source, spec.protocol,
        strands_tools=bool(spec.strands_tools),
        model_provider=spec.model_provider.kind if spec.model_provider else None,
        agent_context=spec.agent_context is not None,
        strands_harness=spec.strands_harness,
    )


def _tool_pins(spec: AgentSpec, requirements: list[str]) -> list[str]:
    # SB-3: a runtime custom tool's own pins join the member's list (pinned by its
    # schema; one already listed is not repeated)
    return [r for r in custom_tool_requirements(spec) if r not in requirements]


def _method_requirements(spec: AgentSpec) -> list[str]:
    return (
        _spec_platform_requirements(spec)
        + spec.requirements
        + _tool_pins(spec, spec.requirements)
    )


def package_key(agent: Agent) -> str:
    """The deployment package's S3 key: `agents/<name>/…`, under `projects/<pid>/` for
    an agent of an isolated project (projects design §10.10)."""
    return project_storage.artifact_key(
        agent.project_id, f"agents/{agent.name}/deployment_package.zip"
    )


def _resolve_agent_tools(agent: Agent, spec: AgentSpec) -> AgentSpec:
    """strands-builder SB-2: re-read every agent tool's runtime facts from the ledger
    and store them on the row, so the provision stage grants exactly what the
    generated code calls (a ref the save path missed, or one whose target moved)."""
    if not spec.agent_tools:
        return spec
    from sqlalchemy.orm import object_session

    from app.services.agent_tools import resolved_spec

    db = object_session(agent)
    if db is None:
        raise RuntimeError("agent row is detached — cannot resolve its agent tools")
    resolved = resolved_spec(db, spec, agent_id=agent.id, workspace_id=agent.workspace_id)
    refs = [ref.model_dump() for ref in resolved.agent_tools]
    if refs != [ref.model_dump() for ref in spec.agent_tools]:
        # the pipeline commits with the stage's status, before provision reads the row
        agent.spec = {**(agent.spec or {}), "agent_tools": refs}
    return resolved


def _gate_custom_tools(agent: Agent, spec: AgentSpec) -> AgentSpec:
    """strands-builder SB-3: refuse an unapproved custom tool version or a sandbox
    tool the workspace does not allow, and store the Code Interpreter id the
    workspace setting names on the row (the provision stage reads the row)."""
    if not (spec.custom_tools or spec.sandbox_tools or spec.code_interpreter_id):
        return spec
    from sqlalchemy.orm import object_session

    from app.core.project_scope import project_context
    from app.models.ledger import Workspace
    from app.services.custom_tools import assert_deployable

    db = object_session(agent)
    if db is None:
        raise RuntimeError("agent row is detached — cannot check its custom tools")
    with project_context(agent.project_id):
        gated = assert_deployable(
            db, spec, workspace=db.get(Workspace, agent.workspace_id),
            project_id=agent.project_id,
        )
    if gated.code_interpreter_id != spec.code_interpreter_id:
        stored = {**(agent.spec or {})}
        if gated.code_interpreter_id is None:
            stored.pop("code_interpreter_id", None)
        else:
            stored["code_interpreter_id"] = gated.code_interpreter_id
        agent.spec = stored
    return gated



# ---------------------------------------------------------------------------
# Building an agent's zip, healing a conversion twin's stale pins (#300)
#
# A Runtime converted from a Harness stores exact pins resolved against the
# platform's requirement lists as they stood at conversion time. When those lists
# later move (`boto3>=1.43.66` forcing `botocore>=1.43.66`; `strands-agents==1.47.0`
# capping `mcp<2.0.0`), the twin's pins stop locking and every rebuild — redeploy,
# canary candidate, canary rollback — fails at the lock compile. The forms cannot
# edit a twin's requirements, so the member has no way out; the build re-resolves
# them once instead. Pins that still lock are never touched (T10: a rebuild of an
# unchanged spec installs the same thing).
# ---------------------------------------------------------------------------

_HEAL_REASON = "conversion pins no longer lock against the platform's current requirements"


def _named_conflict(
    err: LockResolveError,
    own: list[str],
    platform: list[str],
    *,
    twin: bool,
    note: str = "",
) -> str | None:
    """A lock failure restated around the agent's own pins, or ``None`` when the
    resolver names none of them — no usable wheel, unknown package, or a conflict
    entirely inside the platform's lists — so the caller re-raises the original.

    The summary drops the container/vendor hints the plain message carries: those
    fix a missing wheel, not a version conflict. A twin gets no ``Fix:`` clause —
    its pins came from the conversion, not from anything the member can edit.
    """
    own_hit = conflicting_requirements(err.raw, own)
    if not own_hit:
        return None
    platform_hit = conflicting_requirements(err.raw, platform)
    pins = ", ".join(own_hit)
    other = (
        f"the platform's {', '.join(platform_hit)}"
        if platform_hit
        else "the other requirements of the build"
    )
    message = (
        f"{_LOCK_FAILED}{note}: {summarize_resolver_failure(err.raw)} "
        f"This agent's pin(s) {pins} conflict with {other}."
    )
    if not twin:
        message += f" Fix: update or remove {pins} in the agent's requirements."
    return message


def _ranges_no_longer_fit(
    first: LockResolveError,
    stale: list[str],
    inputs: list[str],
    platform: list[str],
    exc: ValueError,
) -> str:
    """The twin's re-resolve itself failed: the Harness's own ranges no longer fit.

    No re-convert suggestion — a re-export of the same Harness yields the same
    ranges, so it would fail the same way.
    """
    head = _named_conflict(first, stale, platform, twin=True) or (
        f"{_LOCK_FAILED}: {summarize_resolver_failure(first.raw)}"
    )
    detail = str(exc)
    range_hit = conflicting_requirements(detail, inputs)
    platform_hit = conflicting_requirements(detail, platform)
    where = ""
    if range_hit:
        against = f" against the platform's {', '.join(platform_hit)}" if platform_hit else ""
        where = f" ({', '.join(range_hit)}{against})"
    message = (
        f"{head} This agent was converted from a Harness; re-resolving its pins from the "
        f"source Harness's ranges against the platform's current requirements also "
        f"failed — the source ranges no longer fit the platform's current "
        f"requirements{where}."
    )
    if not range_hit:
        message += f" Resolver: {summarize_resolver_failure(detail)}"
    return message


def build_agent_zip(
    spec: AgentSpec,
    code: str,
    build_dir: Path,
    *,
    log: Callable[[str], None],
    resolver: Callable[[list[str], list[str]], list[str]] | None = None,
    **build_zip_kwargs: Any,
) -> tuple[Path, list[str] | None]:
    """Build ``spec``'s zip from ``platform + spec.requirements`` → ``(zip, repinned)``.

    The one entry point for every zip build of an agent spec (the package stage and
    the canary mint), so both heal the same way. ``repinned`` is ``None`` unless a
    conversion twin's pins were re-resolved, in which case it is the list the zip
    was actually built from and the caller persists it where its contract allows.

    On a lock failure:

    * not a twin (no ``spec.source_harness``) → never re-resolved; the error names
      the agent's own conflicting pin(s) and the fix when the resolver names them;
    * a twin → re-resolve ``reresolve_inputs(spec.requirements,
      spec.requirement_ranges)`` against the *current* platform lists and retry the
      lock once. A re-resolve that changes nothing, fails, or still does not lock
      raises with the conflict named, never a second retry.

    A failed pip install is never healed — only the lock compile is.
    ``resolver`` defaults to ``resolve_pins`` (looked up at call time, so tests can
    patch it); ``build_zip_kwargs`` go to both ``build_zip`` attempts.
    """
    platform = _spec_platform_requirements(spec)
    try:
        return build_zip(code, _method_requirements(spec), build_dir, **build_zip_kwargs), None
    except LockResolveError as first:
        stale = list(spec.requirements)
        if not spec.source_harness:
            named = _named_conflict(first, stale, platform, twin=False)
            if named is None:
                raise
            raise LockResolveError(named, first.raw) from first
        inputs = reresolve_inputs(stale, spec.requirement_ranges or [])
        try:
            repinned = (resolver or resolve_pins)(inputs, platform)
        except ValueError as exc:
            raise LockResolveError(
                _ranges_no_longer_fit(first, stale, inputs, platform, exc), first.raw
            ) from exc
        if repinned == stale:
            named = _named_conflict(first, stale, platform, twin=True)
            if named is None:
                raise
            raise LockResolveError(named, first.raw) from first

    changed = [f"{old} → {new}" for old, new in zip(stale, repinned, strict=False) if old != new]
    log(f"{_HEAL_REASON} — re-resolved: {', '.join(changed)}")
    try:
        zip_path = build_zip(
            code, platform + repinned + _tool_pins(spec, repinned), build_dir,
            **build_zip_kwargs,
        )
    except LockResolveError as second:
        named = _named_conflict(
            second, repinned, platform, twin=True,
            note=" after re-resolving this converted agent's pins against the "
                 "platform's current requirements",
        )
        if named is None:
            raise
        raise LockResolveError(named, second.raw) from second
    return zip_path, repinned


def _persist_requirements(ctx: StageContext, agent: Agent, requirements: list[str]) -> None:
    """Write healed pins onto the row's spec and the in-memory ``agent``.

    Same shape as byoc's ``_stamp_provenance``: a fresh session and a new dict, so
    the JSON column is seen as changed. ``_finish`` then stamps this spec as the one
    deployed, the next rebuild starts from pins that lock, and a resumed job's
    package stage locks them first time instead of healing again.
    """
    db = ctx.session()
    try:
        row = db.get(Agent, agent.id)
        spec = dict(row.spec)
        spec["requirements"] = list(requirements)
        row.spec = spec
        db.commit()
        agent.spec = spec
    finally:
        db.close()


def _deploy_spec(spec: dict[str, Any], workspace: WorkspaceContext) -> AgentSpec:
    """The spec every stage builds from: the stored one, with an attached COA context
    layer expanded into its as_user MCP tool + prompt addendum (gateway mode: the
    managed gateway's URL for the template's ``CONTEXT_GATEWAY`` block + the addendum,
    no tool). One expansion feeds the template, the execution role, the environment
    and the return-URL allow-list; the stored spec (and its snapshots) keep only
    ``context_layer``."""
    resolved = context_layer_service.deploy_spec(spec, workspace.id)
    if resolved.refund_workshop:
        from app.services.refund_workshop import validate_binding

        validate_binding(resolved, workspace)
    return resolved


def _stage_generate(ctx: StageContext, agent: Agent) -> StageResult:
    spec = _resolve_agent_tools(agent, _deploy_spec(agent.spec, ctx.workspace))
    spec = _gate_custom_tools(agent, delegation.resolve_for_deploy(agent, spec, ctx.log))
    code, source = _generate_code(spec)
    ctx.scratch["code"] = code
    ctx.log(f"{source} · {len(code)} bytes · model {spec.model_id}")
    return StageResult(detail=f"{source} · {len(code)} bytes")


def _stage_package(ctx: StageContext, agent: Agent) -> StageResult:
    from app.deployer.input_contract import record_input_contract

    bucket = ctx.workspace.resources.get("artifacts_bucket")
    if not bucket:
        raise RuntimeError(
            "artifacts_bucket missing from this workspace's resource map — run its bootstrap"
        )
    spec = _deploy_spec(agent.spec, ctx.workspace)
    code = ctx.scratch.get("code") or _generate_code(spec)[0]

    build_dir = Path(f"/tmp/launchpad_build_{agent.name}")
    t0 = time.monotonic()
    bundled: dict[str, Any] = {}

    def _on_pkg_ready(pkg_dir: Path) -> None:
        if spec.code_bundle:
            count = write_bundle_files(spec, pkg_dir)
            ctx.log(f"bundle files staged: {count} (+ main.py)")
        if spec.custom_tools:
            count = write_custom_tool_files(spec, pkg_dir)
            ctx.log(f"custom tools staged: {count} under custom_tools/")
        bundled.update(bundle_skills(spec, code, pkg_dir, ctx.log, ctx.workspace,
                                     project_id=agent.project_id))

    zip_path, repinned = build_agent_zip(
        spec,
        code,
        build_dir,
        log=ctx.log,
        on_pkg_ready=_on_pkg_ready,
        on_lock_ready=lambda count: ctx.log(
            f"requirements locked · {count} packages pinned with hashes"
        ),
    )
    if repinned is not None:
        # only after the healed pins actually built — a failed retry persists nothing
        _persist_requirements(ctx, agent, repinned)
    pip_secs = time.monotonic() - t0
    size_mb = zip_path.stat().st_size / 1e6

    s3_key = package_key(agent)
    ctx.workspace.client("s3").upload_file(str(zip_path), bucket, s3_key)
    ctx.scratch["s3_bucket"], ctx.scratch["s3_key"] = bucket, s3_key
    record_input_contract(ctx, code)
    ctx.log(f"pip+zip {pip_secs:.1f}s · {size_mb:.1f}MB → s3://{bucket}/{s3_key}")
    detail = f"pip+zip {pip_secs:.1f}s · {size_mb:.1f}MB · s3 ✓"
    if bundled.get("bundled"):
        detail += f" · skills: {', '.join(bundled['bundled'])}"
    return StageResult(detail=detail)


def _stage_provision(ctx: StageContext, agent: Agent, iam_client: Any = None) -> StageResult:
    spec = _deploy_spec(agent.spec, ctx.workspace)

    def pin_role(role_id: str) -> None:
        # Commit before marking provision successful. A restarted worker rebuilds
        # its scratch dictionary and must still prove the exact same role.
        from app.services.refund_workshop import require

        with ctx.session() as db:
            job = db.get(Job, ctx.job_id)
            require(job and job.payload.get("agent_id") == agent.id
                    and job.payload.get("deployment_id") == ctx.deployment_id
                    and job.payload.get("workshop_role_id", role_id) == role_id)
            job.payload = {**job.payload, "workshop_role_id": role_id}
            db.commit()

    role_arn, detail = agent_iam.provision_execution_role(
        agent, spec, get_settings(), ctx.workspace, ctx.log, iam=iam_client,
        **({"pin_role": pin_role} if spec.refund_workshop else {}),
    )
    ctx.scratch["execution_role_arn"] = role_arn
    return StageResult(detail=detail)


def _stage_deploy(ctx: StageContext, agent: Agent) -> StageResult:
    resources = ctx.workspace.resources
    client = control_client(ctx.workspace)
    mode = ctx.scratch.get("mode", "create")
    db = ctx.session()
    try:
        row = db.get(Agent, agent.id)
        # Resolve inbound auth ONCE per deploy (spec > workspace default > IAM)
        # and snapshot the choice onto the row below — consumers (Chat, /v1,
        # the console badge) read the snapshot, never re-resolve.
        resolved_auth = inbound_auth_service.resolve_for_agent(row, db)
        if row.spec.get("refund_workshop") and resolved_auth.mode != "iam":
            raise ValueError("The refund workshop requires IAM inbound authentication")
        authorizer = inbound_auth_service.authorizer_configuration(resolved_auth)
        # the network rides every create AND update (design §12.6): a re-publish with
        # a changed profile moves the runtime, an unchanged one keeps it
        vpc = spec_vpc(AgentSpec(**row.spec), row.workspace_id)
        ctx.log(f"network: {describe_network(vpc)}")
        if mounts := describe_mounts(AgentSpec(**row.spec)):
            ctx.log(mounts)
        # §10.8: an isolated project's model through its inference profile (once, not
        # per retried call)
        model_env = model_profile.model_environment(
            row.project_id, AgentSpec(**row.spec), ctx.workspace, ctx.log
        )

        def _kwargs() -> dict:
            spec = _deploy_spec(row.spec, ctx.workspace)
            environment = with_mounts_env(
                runtime_environment(spec, resources, agent_id=row.id,
                                    workspace_id=row.workspace_id or ""), spec
            )
            environment.update(model_env)
            role = ctx.scratch.get("execution_role_arn")
            if spec.refund_workshop:
                from app.services.refund_workshop import check_owner, require

                check_owner(row, ctx.workspace)
                job = db.get(Job, ctx.job_id)
                require(not model_env and job and job.payload.get("agent_id") == row.id
                        and job.payload.get("deployment_id") == ctx.deployment_id)
                verified = agent_iam.verify_workshop_role(
                    ctx.workspace.client("iam"), row, spec,
                    agent_iam.role_context(ctx.workspace, row.project_id),
                    job.payload.get("workshop_role_id"),
                )
                require(role is None or role == verified)
                role = verified
            return {
                "s3_bucket": ctx.scratch.get("s3_bucket")
                or resources.get("artifacts_bucket", ""),
                "s3_key": ctx.scratch.get("s3_key") or package_key(row),
                "role_arn": role or resources.get("execution_role_arn", ""),
                "environment": environment,
                # A2A runtimes must echo the protocol on update too —
                # UpdateAgentRuntime resets an omitted protocolConfiguration
                "protocol": spec.protocol,
                # Same contract as protocol: echoed on every update. None (IAM)
                # omits the field, which resets a JWT runtime back to SigV4 —
                # that IS the JWT→IAM transition.
                "authorizer_configuration": authorizer,
                # session storage + BYO mounts — likewise reset when omitted on update
                "filesystem_configurations": filesystem_configurations(spec, row.id) or None,
                "vpc": vpc,
                # cost-tags §1.2: the full set (agent id, workspace) on create and update
                "tags": cost_tags.agent_tags(row, row.workspace_id),
                **runtime_config_kwargs(spec),
            }

        if mode == "update" and row.resource_id:  # re-publish → UpdateAgentRuntime (new version)
            runtime_id = row.resource_id
            # keep the mounts added outside the platform (UpdateAgentRuntime would
            # detach them): the spec's entries + the live runtime's foreign ones
            live = rt.get_runtime(client, runtime_id)
            spec = _deploy_spec(row.spec, ctx.workspace)
            update_kwargs = {
                **({} if spec.refund_workshop else _kwargs()),
                **runtime_config_kwargs(spec, updating=True, live=live),
                "filesystem_configurations": runtime_update_mounts(
                    client, runtime_id, spec, live_runtime=live, agent_id=row.id,
                    managed_paths=published_mount_paths(db, row.id), vpc=vpc, log=ctx.log),
            }
            updated = agent_iam.retry_iam_propagation(
                lambda: rt.update_code_runtime(
                    client, runtime_id=runtime_id,
                    **({**_kwargs(), **update_kwargs} if spec.refund_workshop else update_kwargs),
                ),
                ctx.log,
            )
            row.version = str(updated.get("agentRuntimeVersion", row.version or "1"))
            db.commit()
            ctx.log(
                f"UpdateAgentRuntime accepted · runtimeId {runtime_id} · "
                f"new version {row.version} · inbound auth {resolved_auth.mode}"
            )
        elif row.resource_id:
            runtime_id = row.resource_id
            ctx.log(f"resuming — runtime {runtime_id} already created, polling status")
        else:
            created = agent_iam.retry_iam_propagation(
                lambda: rt.create_code_runtime(
                    client, runtime_name=sanitize_runtime_name(row.name), **_kwargs()
                ),
                ctx.log,
            )
            runtime_id = created["agentRuntimeId"]
            row.resource_id = runtime_id
            row.arn = created["agentRuntimeArn"]
            row.version = str(created.get("agentRuntimeVersion", "1"))
            db.commit()
            ctx.log(
                f"CreateAgentRuntime accepted · runtimeId {runtime_id} · "
                f"inbound auth {resolved_auth.mode}"
            )

        ready = rt.wait_runtime_ready(
            client, runtime_id, on_status=lambda s: ctx.log(f"runtime status: {s}")
        )
        row.arn = ready["agentRuntimeArn"]
        # The inbound-auth snapshot lands only once the runtime is READY on the
        # version that carries it: a Create/Update that is accepted and then
        # fails leaves the ledger on the mode the live runtime still serves.
        # A resumed job (create already accepted, or an update re-issued)
        # reaches this line too, so the snapshot is never skipped.
        inbound_auth_service.record_deployed_auth(row, resolved_auth)
        row.version = str(ready.get("agentRuntimeVersion", row.version or "1"))
        from app.deployer.input_contract import stamp_input_contract

        stamp_input_contract(ctx, db, row)
        db.commit()
        # as_user return-URL allow-list on the runtime's auto-created workload
        # identity, reconciled on every deploy (create and redeploy)
        detail = f"READY · {ready['agentRuntimeArn']}"
        if not register_return_url_stage(
            client, _deploy_spec(row.spec, ctx.workspace), runtime_id, ctx.log
        ):
            detail += f" · {RETURN_URL_WARNING}"
        return StageResult(detail=detail)
    finally:
        db.close()


def _stage_register(ctx: StageContext, agent: Agent) -> StageResult:
    from app.deployer.registration import register_stage

    return register_stage(ctx, agent)


STAGES = {
    "generate": _stage_generate,
    "package": _stage_package,
    "provision": _stage_provision,
    "deploy": _stage_deploy,
    "register": _stage_register,
}

register_method("zip_runtime", STAGES)
register_method("studio", STAGES)  # studio agents ride the same zip fast path


def delete_agent_resources(agent: Agent, workspace: WorkspaceContext) -> None:
    if not agent.resource_id:
        return
    client = control_client(workspace)
    # a gated agent serves through named endpoints; AgentCore refuses to delete a
    # runtime that still has them (Agent-DLC §6)
    from app.dlc.releases import delete_endpoints, delete_runtime_or_defer

    delete_endpoints(agent, client)
    delete_runtime_or_defer(agent, client)
