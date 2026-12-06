import type { CpuArchitecture, RuntimeConfigInput } from "./api";

// Agent Runtime intent, separate from published runtime versions and worker defaults.
export const RUNTIME_MEMORY_BASELINES = [1024, 2048, 4096, 8192] as const;

export const runtimeConfigSupported = (method: string): boolean =>
  ["zip_runtime", "studio", "container", "byoc"].includes(method);

/** Fresh intent only. An old stored spec without this field stays unconfigured. */
export const defaultRuntimeConfig = (): RuntimeConfigInput => ({
  platform_version: "V2",
  billing_model: "consumption",
  minimum_memory_mib: null,
});

/** Platform V1 is being retired (GLOSSARY.md): a new agent never chooses it, and only an
 *  agent whose stored spec already names V1 may keep it — mirrors the backend's
 *  `platform_version_gate`. */
export const v1Allowed = (storedPlatform: string | null | undefined): boolean =>
  storedPlatform === "V1";

/** The platform a stored spec's `runtime_config` names; null when it names none (a
 *  legacy agent keeping whatever AWS gave it). */
export const platformVersionOf = (
  config: RuntimeConfigInput | null | undefined,
): RuntimeConfigInput["platform_version"] | null =>
  config?.platform_version === "V1" || config?.platform_version === "V2" ? config.platform_version : null;

/** Regions where Runtime V2 offers X86_64 — mirrors `X86_REGIONS` in
 *  backend/app/services/agentcore/runtime.py (a backend test keeps the two equal). */
export const X86_REGIONS: readonly string[] = [
  "us-east-1", "us-east-2", "us-west-2", "ca-central-1", "sa-east-1",
  "eu-central-1", "eu-west-1", "eu-west-2", "eu-west-3",
  "ap-south-1", "ap-southeast-1", "ap-southeast-2", "ap-northeast-1", "ap-northeast-2",
];

/** Only BYOC may choose X86_64 — the platform-generated methods build for ARM64. */
export const cpuArchitectureSupported = (method: string): boolean => method === "byoc";

export const x86Available = (region: string | null | undefined): boolean =>
  !!region && X86_REGIONS.includes(region);

/** The CPU architecture a config names (absent = ARM64, the AWS default). */
export const cpuArchitectureOf = (config: RuntimeConfigInput | null | undefined): CpuArchitecture =>
  config?.cpu_architecture === "X86_64" ? "X86_64" : "ARM64";

/** X86_64 needs V2: picking it on a V1 config moves the platform to V2. */
export function withCpuArchitecture(
  config: RuntimeConfigInput | null | undefined,
  cpu: CpuArchitecture,
): RuntimeConfigInput {
  const current = config ?? defaultRuntimeConfig();
  if (cpu === "ARM64") {
    const rest = { ...current };
    delete rest.cpu_architecture;
    return rest;
  }
  return { ...current, platform_version: "V2", cpu_architecture: "X86_64" };
}

export function runtimeConfigValid(config: RuntimeConfigInput | null | undefined): boolean {
  if (config == null) return true;
  if (config.platform_version !== "V1" && config.platform_version !== "V2") return false;
  if (config.cpu_architecture === "X86_64" && config.platform_version !== "V2") return false;
  if (config.billing_model === "consumption") return config.minimum_memory_mib == null;
  return config.billing_model === "committed_baseline" &&
    config.platform_version === "V2" &&
    RUNTIME_MEMORY_BASELINES.some((size) => size === config.minimum_memory_mib);
}

/** V1 cannot carry a committed baseline or X86_64; switching platforms clears stale intent. */
export function withRuntimePlatform(
  config: RuntimeConfigInput | null | undefined,
  platform: RuntimeConfigInput["platform_version"],
): RuntimeConfigInput {
  const current = config ?? defaultRuntimeConfig();
  return platform === "V1"
    ? { platform_version: platform, billing_model: "consumption", minimum_memory_mib: null }
    : { ...current, platform_version: platform };
}
