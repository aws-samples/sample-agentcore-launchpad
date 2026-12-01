import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { api, type ByocImagePlatforms, type CpuArchitecture, errorMessage } from "../../../lib/api";
import { cpuArchitectureOf, withCpuArchitecture, x86Available } from "../../../lib/runtime-config";
import { useWorkspace } from "../../../workspace/workspace-context";
import { Alert } from "../../ui";
import type { SectionProps } from "./wizardKit";

const ECR_URI = /^\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com(\.cn)?\/\S+$/;
const DEBOUNCE_MS = 600;

/** What a brought ECR image runs on, read once the URI settles: the CPU architecture
 *  is preselected to match a single-architecture image (create only — `locked` on an
 *  edit, where AWS fixes it) and a mismatch is flagged before the deploy refuses it. */
export function ByocImageArchitecture({
  form, set, locked = false,
}: Pick<SectionProps, "form" | "set"> & { locked?: boolean }) {
  const { t } = useTranslation();
  const region = useWorkspace().current?.region ?? null;
  const uri = form.byocImageUri.trim();
  const [state, setState] = useState<{ uri: string; report?: ByocImagePlatforms; error?: string } | null>(null);
  const picked = useRef<string | null>(null);
  const cpu = cpuArchitectureOf(form.runtimeConfig);

  useEffect(() => {
    if (!ECR_URI.test(uri)) {
      setState(null);
      return;
    }
    let live = true;
    const timer = setTimeout(() => {
      setState({ uri });
      api.byocImagePlatforms(uri)
        .then((report) => live && setState({ uri, report }))
        .catch((err) => live && setState({ uri, error: errorMessage(err) }));
    }, DEBOUNCE_MS);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [uri]);

  const report = state?.uri === uri ? state.report : undefined;
  // preselect once per image: a single-architecture image the workspace can run
  const only = report?.readable && report.cpu_architectures.length === 1 ? report.cpu_architectures[0] : null;
  const pickable = only != null && (only === "ARM64" || region == null || x86Available(region));
  useEffect(() => {
    if (locked || !pickable || only == null || picked.current === uri) return;
    picked.current = uri;
    if (only !== cpu) set({ runtimeConfig: withCpuArchitecture(form.runtimeConfig, only as CpuArchitecture) });
  }, [locked, pickable, only, uri, cpu, form.runtimeConfig, set]);

  if (!state || state.uri !== uri) return null;
  if (state.error) return <Alert tone="warn">{state.error}</Alert>;
  if (!report) return <Alert>{t("v2.agents.wizard.runtime.imageChecking")}</Alert>;
  const platform = cpu === "X86_64" ? "linux/amd64" : "linux/arm64";
  if (!report.readable) {
    return <Alert>{t("v2.agents.wizard.runtime.imageUnreadable", { error: report.error ?? "—", platform })}</Alert>;
  }
  const platforms = report.platforms.join(", ");
  if (!report.cpu_architectures.includes(cpu)) {
    return (
      <Alert tone="error">{t("v2.agents.wizard.runtime.imageMismatch", { platforms, cpu })}</Alert>
    );
  }
  return (
    <Alert tone="success">
      {t("v2.agents.wizard.runtime.imageRuns", { platforms })}
      {picked.current === uri && only === cpu && !locked ? ` ${t("v2.agents.wizard.runtime.imagePicked", { cpu })}` : ""}
    </Alert>
  );
}
