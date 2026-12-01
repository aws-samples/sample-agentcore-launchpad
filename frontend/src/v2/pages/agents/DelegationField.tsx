import { X } from "lucide-react";
import { useEffect, useMemo, useRef } from "react";
import { useTranslation } from "react-i18next";

import { api, type AgentInfo } from "../../../lib/api";
import {
  type DelegationAllowRow,
  type DelegationBlock,
  delegationBlock,
  delegationSupported,
  MAX_DELEGATION_ALLOW,
  toggleDelegation,
  withLabels,
} from "../../../lib/delegation";
import { useLoad } from "../../hooks";
import { Button, Field, Select, Tag } from "../../ui";
import type { SectionProps } from "./wizardKit";
import "./strands-sections-sb2.css";

const agentLabel = (agent: AgentInfo) => agent.display_name || agent.name;

/**
 * Delegation (GLOSSARY.md): the "Delegate to other agents" switch and its optional
 * allow-list, for an HTTP Strands runtime or a container agent. Fetches nothing — the
 * agents come in as props: `candidates` are the eligible ones, `blocked` the ineligible
 * ones with their reason (shown folded, as the Agent-tools panel does; the agent itself
 * is never listed). A picked agent that is now ineligible keeps its chip, in warning
 * tone with the reason as its title. Switching off and back on restores the last
 * allow-list rather than widening to every card. Renders nothing where the spec cannot carry Delegation, and on a converted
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
  const remembered = useRef<DelegationAllowRow[]>([]);
  if (locked || !delegationSupported(form)) return null;
  const on = form.delegation != null;
  const allow = form.delegation?.allow ?? [];
  const picked = new Set(allow.map((r) => r.agentId));
  const open = candidates.filter((a) => !picked.has(a.id));
  const unpicked = blocked.filter((b) => !picked.has(b.agent.id));
  const full = allow.length >= MAX_DELEGATION_ALLOW;
  const tooMany = allow.length > MAX_DELEGATION_ALLOW;
  const toggle = (next: boolean) => {
    const r = toggleDelegation(form.delegation, next, remembered.current);
    remembered.current = r.remembered;
    set({ delegation: r.delegation });
  };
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
            onChange={(e) => toggle(e.target.checked)}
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
                  const stale = blocked.find((b) => b.agent.id === row.agentId);
                  const agent = candidates.find((a) => a.id === row.agentId) ?? stale?.agent;
                  const label = agent ? agentLabel(agent) : row.label;
                  return (
                    <Tag
                      key={row.agentId}
                      tone={stale ? "orange" : "blue"}
                      title={stale ? t(`delegation.block.${stale.block}`) : undefined}
                      testId={`v2-delegation-row-${row.agentId}`}
                    >
                      {label}
                      <button
                        type="button"
                        className="v2-tag-x"
                        aria-label={t("delegation.remove", { name: label })}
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
            {unpicked.length > 0 && (
              <details className="sb2-blocked" data-testid="v2-delegation-blocked">
                <summary>{t("delegation.blocked", { count: unpicked.length })}</summary>
                <ul>
                  {unpicked.map(({ agent, block }) => (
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

/** The wizard's Delegation field: loads the project's agents for the allow-list (only
 *  where the field shows) and replaces a loaded agent's id-only labels with its name. */
export function DelegationField(props: SectionProps) {
  const { form, set, promptLocked } = props;
  const supported = delegationSupported(form) && !promptLocked;
  const load = useLoad(
    () => (supported ? api.listAgents() : Promise.resolve({ agents: [] as AgentInfo[] })),
    supported ? "delegation-candidates" : "delegation-off",
  );
  const agents = useMemo(() => load.data?.agents ?? [], [load.data]);
  const selfName = form.name.trim();
  const verdicts = useMemo(
    () => agents.map((agent) => ({ agent, block: delegationBlock(agent, selfName) })),
    [agents, selfName],
  );
  const candidates = verdicts.filter((v) => v.block === null).map((v) => v.agent);
  // the agent itself is never listed (as in the Agent-tools panel)
  const blocked = verdicts.flatMap((v) =>
    v.block !== null && v.block !== "self" ? [{ agent: v.agent, block: v.block }] : [],
  );
  // `set` is a fresh closure every render: the effect reads it through a ref and patches
  // from the latest form, and runs only when some label is actually stale
  const setRef = useRef(set);
  useEffect(() => {
    setRef.current = set;
  });
  const stale = !!form.delegation && withLabels(form.delegation, agents) !== form.delegation;
  useEffect(() => {
    if (!stale) return;
    setRef.current((prev) => (prev.delegation ? { delegation: withLabels(prev.delegation, agents) } : {}));
  }, [stale, agents]);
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
