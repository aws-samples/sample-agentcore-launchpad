import { X } from "lucide-react";
import { useEffect, useMemo } from "react";
import { useTranslation } from "react-i18next";

import { api, type AgentInfo } from "../../../lib/api";
import {
  type DelegationBlock,
  delegationBlock,
  delegationSupported,
  MAX_DELEGATION_ALLOW,
  withLabels,
} from "../../../lib/delegation";
import { useLoad } from "../../hooks";
import { Button, Field, Select, Tag } from "../../ui";
import type { SectionProps } from "./wizardKit";
import "./strands-sections-sb2.css";

const agentLabel = (agent: AgentInfo) => agent.display_name || agent.name;

/**
 * Delegation (GLOSSARY.md): the "Delegate to other agents" switch and its optional
 * allow-list, for an HTTP Strands runtime or a container agent. Pure — the agents come
 * in as props: `candidates` are the eligible ones, `blocked` the ineligible ones with
 * their reason (shown folded, as the Agent-tools panel does; the agent itself is never
 * listed). Renders nothing where the spec cannot carry Delegation, and on a converted
 * agent (`locked`: its exported code never renders the platform template).
 */
export function DelegationFieldView({
  form,
  set,
  candidates,
  blocked = [],
  loading = false,
  error = null,
  reload,
  locked = false,
}: Pick<SectionProps, "form" | "set"> & {
  candidates: AgentInfo[];
  blocked?: { agent: AgentInfo; block: DelegationBlock }[];
  loading?: boolean;
  error?: string | null;
  reload?: () => void;
  locked?: boolean;
}) {
  const { t } = useTranslation();
  if (locked || !delegationSupported(form)) return null;
  const on = form.delegation != null;
  const allow = form.delegation?.allow ?? [];
  const picked = new Set(allow.map((r) => r.agentId));
  const open = candidates.filter((a) => !picked.has(a.id));
  const full = allow.length >= MAX_DELEGATION_ALLOW;
  const tooMany = allow.length > MAX_DELEGATION_ALLOW;
  const add = (id: string) => {
    const agent = candidates.find((a) => a.id === id);
    if (!agent) return;
    set((prev) => {
      const rows = prev.delegation?.allow ?? [];
      if (rows.length >= MAX_DELEGATION_ALLOW || rows.some((r) => r.agentId === id)) return {};
      return { delegation: { allow: [...rows, { agentId: id, label: agentLabel(agent) }] } };
    });
  };
  const remove = (id: string) =>
    set((prev) => (prev.delegation ? { delegation: { allow: prev.delegation.allow.filter((r) => r.agentId !== id) } } : {}));
  return (
    <>
      <Field label={t("delegation.reviewLabel")} hint={t("delegation.hint")}>
        <label className="v2-check">
          <input
            type="checkbox"
            checked={on}
            onChange={(e) => set({ delegation: e.target.checked ? { allow: [] } : null })}
            data-testid="v2-delegation-toggle"
          />
          {t("delegation.label")}
        </label>
      </Field>
      {on && (
        <Field
          label={t("delegation.allowLabel")}
          hint={allow.length ? undefined : t("delegation.allowAllHint")}
          error={tooMany ? t("delegation.tooMany", { max: MAX_DELEGATION_ALLOW }) : undefined}
        >
          <div className="v2-stack" data-testid="v2-delegation-allow">
            {allow.length > 0 && (
              <div className="v2-tags">
                {allow.map((row) => {
                  const agent = candidates.find((a) => a.id === row.agentId);
                  return (
                    <Tag key={row.agentId} tone="blue" testId={`v2-delegation-row-${row.agentId}`}>
                      {agent ? agentLabel(agent) : row.label}
                      <button
                        type="button"
                        className="v2-tag-x"
                        aria-label={t("v2.common.delete")}
                        onClick={() => remove(row.agentId)}
                      >
                        <X size={12} aria-hidden="true" />
                      </button>
                    </Tag>
                  );
                })}
              </div>
            )}
            <div className="sb2-agents-pick">
              <Select
                value=""
                placeholder={
                  loading ? t("v2.common.loading") : open.length ? t("delegation.add") : t("delegation.none")
                }
                options={open.map((a) => ({ value: a.id, label: `${agentLabel(a)} · ${a.method}` }))}
                onChange={(id) => id && add(id)}
                disabled={full || loading || !open.length}
                ariaLabel={t("delegation.add")}
                testId="v2-delegation-add"
              />
              {error && reload && (
                <Button size="sm" onClick={reload}>
                  {t("v2.common.retry")}
                </Button>
              )}
            </div>
            {blocked.length > 0 && (
              <details className="sb2-blocked" data-testid="v2-delegation-blocked">
                <summary>{t("delegation.blocked", { count: blocked.length })}</summary>
                <ul>
                  {blocked.map(({ agent, block }) => (
                    <li key={agent.id}>
                      <span className="mono">{agentLabel(agent)}</span>
                      <span>{t(`delegation.block.${block}`)}</span>
                    </li>
                  ))}
                </ul>
              </details>
            )}
          </div>
        </Field>
      )}
    </>
  );
}

/** The wizard's Delegation field: loads the project's agents for the allow-list and
 *  replaces a loaded agent's id-only labels with its name. */
export function DelegationField(props: SectionProps) {
  const { form, set, promptLocked } = props;
  const supported = delegationSupported(form) && !promptLocked;
  const load = useLoad(() => api.listAgents(), "delegation-candidates");
  const agents = useMemo(() => load.data?.agents ?? [], [load.data]);
  const selfName = form.name.trim();
  const verdicts = useMemo(
    () => agents.map((agent) => ({ agent, block: delegationBlock(agent, selfName) })),
    [agents, selfName],
  );
  const candidates = verdicts.filter((v) => v.block === null).map((v) => v.agent);
  const picked = new Set((form.delegation?.allow ?? []).map((r) => r.agentId));
  // the agent itself is never listed (as in the Agent-tools panel)
  const blocked = verdicts.flatMap((v) =>
    v.block !== null && v.block !== "self" && !picked.has(v.agent.id) ? [{ agent: v.agent, block: v.block }] : [],
  );
  const delegation = form.delegation;
  useEffect(() => {
    if (!delegation || !agents.length) return;
    const next = withLabels(delegation, agents);
    if (next !== delegation) set({ delegation: next });
    // `set` is a fresh closure every render; the labels depend only on these two
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [delegation, agents]);
  if (!supported) return null;
  return (
    <DelegationFieldView
      form={form}
      set={set}
      candidates={candidates}
      blocked={blocked}
      loading={load.loading}
      error={load.error}
      reload={load.reload}
    />
  );
}
