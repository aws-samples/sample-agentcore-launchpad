"""Optional agent-owned Runtime platform and billing intent (not worker defaults)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

RUNTIME_CONFIG_METHODS = frozenset({"zip_runtime", "studio", "container", "byoc"})
BASELINE_MEMORY_MIB = frozenset({1024, 2048, 4096, 8192})
# The CPU architecture AgentCore runs an agent on (devguide runtime-how-it-works § CPU
# architecture). ARM64 is the AWS default; X86_64 needs platform version V2.
CpuArchitecture = Literal["ARM64", "X86_64"]
DEFAULT_CPU_ARCHITECTURE: CpuArchitecture = "ARM64"
# Methods that may choose X86_64: only BYOC brings its own code, image or Dockerfile
# (the reason to need x86 — a vendor binary, an x86-only wheel). The platform-generated
# methods (container, zip_runtime, studio) build for ARM64.
X86_METHODS = frozenset({"byoc"})


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform_version: Literal["V1", "V2"]
    billing_model: Literal["consumption", "committed_baseline"]
    minimum_memory_mib: StrictInt | None = None
    # Fixed at CreateAgentRuntime — an agent never changes it. ARM64 is left out of
    # every dump, so stored specs, snapshots and fixtures written before the field
    # existed read the same as new ARM64 ones.
    cpu_architecture: CpuArchitecture = Field(
        default=DEFAULT_CPU_ARCHITECTURE, exclude_if=lambda v: v == DEFAULT_CPU_ARCHITECTURE
    )

    @model_validator(mode="after")
    def _billing_configuration(self) -> "RuntimeConfig":
        if self.billing_model == "consumption":
            if self.minimum_memory_mib is not None:
                raise ValueError("consumption billing cannot set minimum_memory_mib")
        elif self.platform_version != "V2" or self.minimum_memory_mib not in BASELINE_MEMORY_MIB:
            raise ValueError(
                "committed_baseline requires V2 and minimum_memory_mib of "
                "1024, 2048, 4096 or 8192"
            )
        return self

    @model_validator(mode="after")
    def _cpu_architecture(self) -> "RuntimeConfig":
        if self.cpu_architecture == "X86_64" and self.platform_version != "V2":
            raise ValueError("the X86_64 CPU architecture requires platform version V2")
        return self


def cpu_architecture_of(runtime_config: "RuntimeConfig | dict | None") -> CpuArchitecture:
    """The CPU architecture a stored or parsed runtime_config names (absent: ARM64)."""
    if runtime_config is None:
        return DEFAULT_CPU_ARCHITECTURE
    if isinstance(runtime_config, RuntimeConfig):
        return runtime_config.cpu_architecture
    value = runtime_config.get("cpu_architecture")
    return value if value == "X86_64" else DEFAULT_CPU_ARCHITECTURE
