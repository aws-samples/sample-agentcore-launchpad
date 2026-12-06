"""Agent-specific Runtime configuration resolution, shared by deployers and canary.

AWS preserves an omitted platformVersion but REPLACES resourceConfigurations on
update. Unconfigured legacy agents must echo live resources; only explicit
consumption may deliberately drop a committed baseline. No worker defaults live here.

The CPU architecture is immutable and an omitted ``cpuConfigurations`` on update
means ARM64 — so an X86_64 runtime gets it echoed on every update, legacy or not
(probed live 2026-12-01, `backend/scripts/probe_runtime_x86.py`).
"""

from copy import deepcopy
from typing import Any

from app.core.errors import AppError
from app.schemas.agent import AgentSpec
from app.schemas.runtime_config import DEFAULT_CPU_ARCHITECTURE, CpuArchitecture, RuntimeConfig
from app.services.agentcore import runtime as rt


def live_cpu_architecture(detail: dict[str, Any]) -> CpuArchitecture:
    """The CPU architecture a GetAgentRuntime response names. A runtime created before
    AWS offered x86 reports no ``cpuConfigurations`` and runs ARM64 (the documented
    default); an unknown value is refused rather than reduced to ARM64."""
    entries = detail.get("cpuConfigurations")
    if not entries:
        return DEFAULT_CPU_ARCHITECTURE
    arch = entries[0].get("architecture") if isinstance(entries[0], dict) else None
    if arch == "X86_64":
        return "X86_64"
    if arch == "ARM64":
        return "ARM64"
    raise RuntimeError(
        "Runtime CPU architecture metadata is unsupported; recovery requires review"
    )


def carry_runtime_config(spec: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    """Full replacement by an old client/bundle keeps an explicit target choice.

    Absence/null is no intent; an explicit consumption object always wins. This
    carries ledger intent only, never inventing settings for a legacy agent.
    """
    result = deepcopy(spec)
    if result.get("runtime_config") is None and previous.get("runtime_config") is not None:
        result["runtime_config"] = deepcopy(previous["runtime_config"])
    return result


def captured_runtime_config(detail: dict[str, Any]) -> RuntimeConfig:
    """Capture proven AWS settings before a publish, or from an immutable version.

    Unlike ordinary legacy updates, a restore must SEND the original platform.
    A runtime not updated since AWS introduced platform versions reports neither
    ``platformVersion`` nor ``resourceConfigurations`` (most live runtimes did, as
    of 2026-11); it is V1 on consumption, the documented create default, since
    resource configurations exist only on V2. A missing platform alongside
    resources, an unknown platform, or an unknown resource shape is refused rather
    than reduced to consumption or a guessed baseline.
    """
    platform = detail.get("platformVersion")
    resources = detail.get("resourceConfigurations")
    cpu = live_cpu_architecture(detail)
    if platform is None and (resources is None or resources == []) and cpu == "ARM64":
        return RuntimeConfig(platform_version="V1", billing_model="consumption")
    if platform not in {"V1", "V2"}:
        raise RuntimeError(
            "original Runtime platform metadata is missing; recovery requires review"
        )
    if resources is None or resources == []:
        return RuntimeConfig(platform_version=platform, billing_model="consumption",
                             cpu_architecture=cpu)
    if (
        not isinstance(resources, list)
        or len(resources) != 1
        or not isinstance(resources[0], dict)
        or set(resources[0]) != {"minimumMemoryInMiB"}
    ):
        raise RuntimeError(
            "original Runtime resource configuration is unsupported; recovery requires review"
        )
    return RuntimeConfig(
        platform_version=platform, billing_model="committed_baseline",
        minimum_memory_mib=resources[0]["minimumMemoryInMiB"], cpu_architecture=cpu,
    )


def original_runtime_config(control: Any, runtime_id: str, version: str | None) -> RuntimeConfig:
    """Read only a proven pre-candidate version, never the rejected current version."""
    if not isinstance(version, str) or not version.isascii() or not version.isdecimal() or (
        not 1 <= len(version) <= 5 or version.startswith("0")
    ):
        raise RuntimeError("original Runtime version is not proven; recovery requires review")
    detail = rt.get_runtime(control, runtime_id, version=version)
    if detail.get("agentRuntimeVersion") != version:
        raise RuntimeError("original Runtime version read did not match; recovery requires review")
    return captured_runtime_config(detail)


def cpu_configurations(cpu_architecture: str) -> list[dict[str, str]] | None:
    """``cpuConfigurations`` for a Create/UpdateAgentRuntime: X86_64 is sent on create
    AND echoed on every update — an UPDATE that omits it requests ARM64 and is refused
    on an x86 runtime ("cpuConfigurations.architecture cannot be changed after
    CreateAgentRuntime (existing=X86_64, requested=ARM64)", probed live 2026-12-01).
    ARM64 is omitted, the AWS default both ways, so ARM64 requests are unchanged."""
    if cpu_architecture == DEFAULT_CPU_ARCHITECTURE:
        return None
    return [{"architecture": cpu_architecture}]


def assert_cpu_architecture_unchanged(wanted: str, live: dict[str, Any]) -> None:
    """Refuse an update whose spec names another CPU architecture than the runtime
    runs (409 ``agent.cpu_architecture_immutable``): AWS cannot change it, and the
    platform never recreates a runtime to do so."""
    current = live_cpu_architecture(live)
    if wanted != current:
        raise AppError(
            "agent.cpu_architecture_immutable",
            f"this agent's runtime runs on {current}; the CPU architecture is fixed when "
            f"the runtime is created and cannot change to {wanted} — create a new agent",
            {"current": current, "requested": wanted},
            status_code=409,
        )


def runtime_config_kwargs(
    spec: AgentSpec, *, updating: bool = False, live: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Optional kwargs for the Runtime wrappers, never a deployment-time default.

    Updates reuse the same successful GetAgentRuntime as mount preservation (or
    canary's role/version read). A missing live read cannot imply consumption.
    An old create job with no choice keeps its original AWS defaults.
    """
    config = spec.runtime_config
    if config is not None:
        kwargs: dict[str, Any] = {"platform_version": config.platform_version}
        if config.billing_model == "committed_baseline":
            kwargs["resource_configurations"] = [
                {"minimumMemoryInMiB": config.minimum_memory_mib}
            ]
        if updating and live is not None:
            assert_cpu_architecture_unchanged(config.cpu_architecture, live)
        kwargs["cpu_configurations"] = cpu_configurations(config.cpu_architecture)
        return kwargs
    if not updating:
        return {}
    if live is None:
        raise RuntimeError("live Runtime configuration is required to preserve legacy billing")
    # Keep platformVersion omitted: AWS preserves the current platform. Resources
    # are echoed verbatim (including future documented members), not reconstructed.
    resources = live.get("resourceConfigurations")
    kwargs = {"resource_configurations": deepcopy(resources)} if resources is not None else {}
    if (cpu := cpu_configurations(live_cpu_architecture(live))) is not None:
        kwargs["cpu_configurations"] = cpu
    return kwargs


def platform_version_gate(
    spec: AgentSpec, *, previous_spec: dict[str, Any] | None = None,
) -> None:
    """Platform version V1 is being retired (GLOSSARY.md): a new agent never chooses it
    and no agent moves onto it (422 ``runtime_config.v1_retired``). A re-publish of an
    agent whose stored spec already names V1 keeps it — nothing migrates in place."""
    config = spec.runtime_config
    if config is None or config.platform_version != "V1":
        return
    previous = (previous_spec or {}).get("runtime_config") or {}
    if previous.get("platform_version") == "V1":
        return
    raise AppError(
        "runtime_config.v1_retired",
        "Runtime platform version V1 is being retired and a new agent cannot choose "
        "it — use V2",
        {"platform_version": "V1"},
        status_code=422,
    )


def cpu_architecture_gate(
    workspace: Any, spec: AgentSpec, *, previous_spec: dict[str, Any] | None = None,
) -> None:
    """The request-time CPU-architecture checks, before any row or job and without an
    AWS call: X86_64 only where AWS offers it (422 ``agent.cpu_architecture_unavailable``)
    and unchanged on a re-publish of ``previous_spec`` (409
    ``agent.cpu_architecture_immutable``). Whether a brought ECR image is built for it is
    the BYOC generate stage's check (`byoc.check_image_architecture`) and the wizard's
    (``GET /api/agents/byoc/image-platforms``)."""
    from app.schemas.runtime_config import cpu_architecture_of

    cpu = cpu_architecture_of(spec.runtime_config)
    if cpu == "X86_64" and not rt.x86_available(workspace.region):
        raise AppError(
            "agent.cpu_architecture_unavailable",
            f"the X86_64 CPU architecture is not offered in {workspace.region} — use ARM64",
            {"region": workspace.region, "cpu_architecture": cpu},
            status_code=422,
        )
    if previous_spec is not None:
        previous = cpu_architecture_of(previous_spec.get("runtime_config"))
        if cpu != previous:
            raise AppError(
                "agent.cpu_architecture_immutable",
                f"this agent runs on {previous}; the CPU architecture is fixed when the "
                f"runtime is created and cannot change to {cpu} — create a new agent",
                {"current": previous, "requested": cpu},
                status_code=409,
            )
