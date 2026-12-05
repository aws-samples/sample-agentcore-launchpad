import { describe, expect, it } from "vitest";

import {
  cpuArchitectureOf,
  cpuArchitectureSupported,
  defaultRuntimeConfig,
  platformVersionOf,
  RUNTIME_MEMORY_BASELINES,
  runtimeConfigSupported,
  runtimeConfigValid,
  v1Allowed,
  withCpuArchitecture,
  withRuntimePlatform,
  X86_REGIONS,
  x86Available,
} from "./runtime-config";

describe("Runtime intent", () => {
  it("defaults fresh intent to V2/consumption and never shares a mutable object", () => {
    expect(defaultRuntimeConfig()).toEqual({ platform_version: "V2", billing_model: "consumption", minimum_memory_mib: null });
    expect(defaultRuntimeConfig()).not.toBe(defaultRuntimeConfig());
  });

  it.each(RUNTIME_MEMORY_BASELINES)("accepts the %s MiB V2 baseline", (minimum_memory_mib) => {
    expect(runtimeConfigValid({ platform_version: "V2", billing_model: "committed_baseline", minimum_memory_mib })).toBe(true);
  });

  it.each([null, undefined, 512, 3072, 4096.5, Number.NaN])("rejects an absent or unsupported baseline: %s", (minimum_memory_mib) => {
    expect(runtimeConfigValid({ platform_version: "V2", billing_model: "committed_baseline", minimum_memory_mib })).toBe(false);
  });

  it("preserves unknown legacy intent and rejects mismatched billing configurations", () => {
    expect(runtimeConfigValid(null)).toBe(true);
    expect(runtimeConfigValid(undefined)).toBe(true);
    expect(runtimeConfigValid({ platform_version: "V1", billing_model: "committed_baseline", minimum_memory_mib: 4096 })).toBe(false);
    expect(runtimeConfigValid({ ...defaultRuntimeConfig(), minimum_memory_mib: 4096 })).toBe(false);
  });

  it("clears a committed baseline when changing to V1 and does not resurrect it on V2", () => {
    const baseline = { platform_version: "V2" as const, billing_model: "committed_baseline" as const, minimum_memory_mib: 4096 };
    expect(withRuntimePlatform(baseline, "V2")).toEqual(baseline);
    const v1 = withRuntimePlatform(baseline, "V1");
    expect(v1).toEqual({ platform_version: "V1", billing_model: "consumption", minimum_memory_mib: null });
    expect(withRuntimePlatform(v1, "V2")).toEqual(defaultRuntimeConfig());
  });

  it("offers controls only for Runtime-backed methods", () => {
    for (const method of ["zip_runtime", "studio", "container", "byoc"]) expect(runtimeConfigSupported(method)).toBe(true);
    for (const method of ["harness", "discovered_runtime", "coding"]) expect(runtimeConfigSupported(method)).toBe(false);
  });
});

describe("CPU architecture", () => {
  const v2 = { platform_version: "V2" as const, billing_model: "consumption" as const, minimum_memory_mib: null };

  it("offers X86_64 to BYOC only, in the offered Regions", () => {
    expect(cpuArchitectureSupported("byoc")).toBe(true);
    for (const method of ["zip_runtime", "studio", "container", "harness"]) expect(cpuArchitectureSupported(method)).toBe(false);
    expect(x86Available("us-west-2")).toBe(true);
    expect(x86Available("me-central-1")).toBe(false);
    expect(x86Available(null)).toBe(false);
    expect(X86_REGIONS).toHaveLength(14);
  });

  it("reads ARM64 when absent and moves a V1 config to V2 for X86_64", () => {
    expect(cpuArchitectureOf(null)).toBe("ARM64");
    expect(cpuArchitectureOf(v2)).toBe("ARM64");
    const v1 = { ...v2, platform_version: "V1" as const };
    expect(withCpuArchitecture(v1, "X86_64")).toEqual({ ...v2, cpu_architecture: "X86_64" });
    // ARM64 is the default: the field is dropped, not posted
    expect(withCpuArchitecture({ ...v2, cpu_architecture: "X86_64" }, "ARM64")).toEqual(v2);
    expect(withRuntimePlatform({ ...v2, cpu_architecture: "X86_64" }, "V1")).not.toHaveProperty("cpu_architecture");
  });

  it("rejects X86_64 on V1", () => {
    expect(runtimeConfigValid({ ...v2, cpu_architecture: "X86_64" })).toBe(true);
    expect(runtimeConfigValid({ ...v2, platform_version: "V1", cpu_architecture: "X86_64" })).toBe(false);
  });
});

describe("Platform V1 retirement", () => {
  it("allows V1 only to an agent whose stored spec already names it", () => {
    expect(v1Allowed("V1")).toBe(true);
    expect(v1Allowed("V2")).toBe(false);
    expect(v1Allowed(null)).toBe(false);
    expect(v1Allowed(undefined)).toBe(false);
  });

  it("reads the stored platform, null when a legacy spec names none", () => {
    expect(platformVersionOf({ platform_version: "V1", billing_model: "consumption", minimum_memory_mib: null })).toBe("V1");
    expect(platformVersionOf(defaultRuntimeConfig())).toBe("V2");
    expect(platformVersionOf(null)).toBeNull();
    expect(platformVersionOf(undefined)).toBeNull();
  });
});
