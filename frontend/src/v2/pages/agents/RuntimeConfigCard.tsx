import { useTranslation } from "react-i18next";

import type { CpuArchitecture, RuntimeConfigInput } from "../../../lib/api";
import {
  cpuArchitectureOf,
  cpuArchitectureSupported,
  RUNTIME_MEMORY_BASELINES,
  runtimeConfigSupported,
  runtimeConfigValid,
  v1Allowed,
  withCpuArchitecture,
  withRuntimePlatform,
  x86Available,
} from "../../../lib/runtime-config";
import { useWorkspace } from "../../../workspace/workspace-context";
import { Alert, Card, Field, Select } from "../../ui";
import type { SectionProps } from "./wizardKit";

/** Runtime intent only; a legacy edit can leave its live settings unchanged. The CPU
 *  architecture (BYOC only) is chosen at create and read-only on an edit: AWS fixes it.
 *  Platform V1 is being retired: only an agent already stored on V1 may keep it. */
export function RuntimeConfigCard({
  form, set, touched, preserve = false, storedPlatform = null, onCpuArchitecture,
}: Pick<SectionProps, "form" | "set"> & {
  touched: boolean;
  preserve?: boolean;
  /** the platform the edited agent's stored spec names (null: a new agent, or unset) */
  storedPlatform?: RuntimeConfigInput["platform_version"] | null;
  /** the staged BYOC zip's dry resolve is per CPU architecture — re-check it */
  onCpuArchitecture?: (cpu: CpuArchitecture) => void;
}) {
  const { t } = useTranslation();
  const region = useWorkspace().current?.region ?? null;
  if (!runtimeConfigSupported(form.method)) return null;
  const config = form.runtimeConfig;
  const keep = t("v2.agents.wizard.runtime.keep");
  const cpu = cpuArchitectureOf(config);
  // no workspace in context (tests, a console mid-load): the server still decides
  const x86Offered = region == null || x86Available(region);
  return (
    <Card title={t("v2.agents.wizard.runtime.title")} testId="v2-agent-runtime-config">
      {preserve && <Alert>{t("v2.agents.wizard.runtime.preserveHint")}</Alert>}
      <div className="v2-form cols-2">
        <Field label={t("v2.agents.wizard.runtime.platform")} required hint={t("v2.agents.wizard.runtime.platformHint")}>
          <Select
            ariaLabel={t("v2.agents.wizard.runtime.platform")}
            value={config?.platform_version ?? ""}
            placeholder={preserve ? keep : undefined}
            options={[
              { value: "V2", label: t("v2.agents.wizard.runtime.v2") },
              // V1 is being retired: offered only to an agent already on it (never x86)
              { value: "V1", label: t("v2.agents.wizard.runtime.v1"), disabled: !v1Allowed(storedPlatform) },
            ]}
            onChange={(value) => set({
              runtimeConfig: value ? withRuntimePlatform(config, value === "V1" ? "V1" : "V2") : null,
            })}
            testId="v2-agent-platform-version"
          />
        </Field>
        <Field label={t("v2.agents.wizard.runtime.billing")} required hint={t("v2.agents.wizard.runtime.consumptionHint")}>
          <Select
            ariaLabel={t("v2.agents.wizard.runtime.billing")}
            value={config?.billing_model ?? ""}
            disabled={!config}
            placeholder={!config ? keep : undefined}
            options={[
              { value: "consumption", label: t("v2.agents.wizard.runtime.consumption") },
              { value: "committed_baseline", label: t("v2.agents.wizard.runtime.committed"), disabled: config?.platform_version !== "V2" },
            ]}
            onChange={(value) => config && value !== config.billing_model && set({ runtimeConfig: {
              ...config,
              billing_model: value === "consumption" ? "consumption" : "committed_baseline",
              minimum_memory_mib: null,
            } })}
            testId="v2-agent-billing-model"
          />
        </Field>
        {cpuArchitectureSupported(form.method) && (
          <Field
            label={t("v2.agents.wizard.runtime.cpu")}
            required full
            hint={preserve ? t("v2.agents.wizard.runtime.cpuLocked")
              : !x86Offered ? t("v2.agents.wizard.runtime.x86Region", { region })
                : t("v2.agents.wizard.runtime.cpuHint")}
          >
            <Select
              ariaLabel={t("v2.agents.wizard.runtime.cpu")}
              value={cpu}
              disabled={preserve}
              options={[
                { value: "ARM64", label: t("v2.agents.wizard.runtime.arm64") },
                { value: "X86_64", label: t("v2.agents.wizard.runtime.x86"), disabled: !x86Offered && cpu !== "X86_64" },
              ]}
              onChange={(value) => {
                const next: CpuArchitecture = value === "X86_64" ? "X86_64" : "ARM64";
                if (next === cpu) return;
                set({ runtimeConfig: withCpuArchitecture(config, next) });
                onCpuArchitecture?.(next);
              }}
              testId="v2-agent-cpu-architecture"
            />
          </Field>
        )}
        {config?.billing_model === "committed_baseline" && (
          <Field
            label={t("v2.agents.wizard.runtime.baseline")}
            required full
            hint={t("v2.agents.wizard.runtime.baselineHint")}
            error={touched && !runtimeConfigValid(config) ? t("v2.agents.wizard.runtime.errBaseline") : undefined}
          >
            <Select
              ariaLabel={t("v2.agents.wizard.runtime.baseline")}
              value={config.minimum_memory_mib == null ? "" : String(config.minimum_memory_mib)}
              placeholder={t("v2.agents.wizard.runtime.chooseBaseline")}
              options={RUNTIME_MEMORY_BASELINES.map((size) => ({
                value: String(size),
                label: t("v2.agents.wizard.runtime.baselineOption", { memory: size / 1024, cpu: size / 4096 }),
              }))}
              onChange={(value) => set({ runtimeConfig: { ...config, minimum_memory_mib: value ? Number(value) : null } })}
              testId="v2-agent-runtime-baseline"
            />
          </Field>
        )}
      </div>
      {config?.platform_version === "V2" && <Alert>{t("v2.agents.wizard.runtime.v2Hint")}</Alert>}
      {config?.platform_version === "V1" && <Alert tone="warn">{t("v2.agents.wizard.runtime.v1Retiring")}</Alert>}
      <a href="https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-how-it-works.html#runtime-platform-versions" target="_blank" rel="noreferrer">
        {t("v2.agents.wizard.runtime.docs")}
      </a>
    </Card>
  );
}
