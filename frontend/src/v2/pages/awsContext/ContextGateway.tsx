import { useState } from "react";
import { useTranslation } from "react-i18next";

import { CONTEXT_GATEWAY_TOOLS } from "../../../lib/agent-spec";
import { errorMessage, type AgentContextTool } from "../../../lib/api";
import {
  updateContextGateway, type AgentContextDetail, type ContextGateway, type ContextGatewayChange,
} from "../../../lib/api/awsContext";
import { Alert, Button, Card, Descriptions, Field, Select, Tag } from "../../ui";

const base = "v2.awsContext.gateway";
type Action = ContextGatewayChange["action"];

export function ContextTools({ approved, selected, onChange }: {
  approved: readonly AgentContextTool[];
  selected: AgentContextTool[];
  onChange: (tools: AgentContextTool[]) => void;
}) {
  const { t } = useTranslation();
  return (
    <Field label={t(base + ".tools")} hint={t(base + ".toolsHint")}>
      <div className="v2-row" style={{ flexWrap: "wrap" }}>
        {approved.map((name) => {
          const checked = selected.includes(name);
          return <label className="v2-check" key={name}>
            <input type="checkbox" checked={checked} disabled={checked && selected.length === 1}
              onChange={() => onChange(checked ? selected.filter((v) => v !== name) : [...selected, name])} />
            <span className="mono">{name}</span>
          </label>;
        })}
      </div>
    </Field>
  );
}

export function GatewayPanel({ ac, reload }: { ac: AgentContextDetail; reload: () => void }) {
  const { t } = useTranslation();
  const [feedback, setFeedback] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState<ContextGateway>();
  const gw = saved && saved.revision > (ac.gateway?.revision ?? 0) ? saved : ac.gateway;
  const status = gw?.disabled ? "disabled" : gw?.verified ? "verified" :
    gw?.owned || gw?.gateway_id ? "pending" : "unlinked";

  async function run(change: Omit<ContextGatewayChange, "revision">) {
    if (busy) return;
    setBusy(true);
    setFeedback(null);
    try {
      const next = await updateContextGateway(ac.id, { ...change, revision: gw?.revision ?? 0 });
      setSaved(next);
      const { migration } = next;
      setFeedback({ ok: !migration?.residual && !migration?.unverified,
        text: migration ? t(base + ".migration", migration) : t(base + ".saved") });
    } catch (e) {
      setFeedback({ ok: false, text: errorMessage(e) });
    } finally {
      setBusy(false);
      reload();
    }
  }

  return <Card title={t(base + ".title")} sub={t(base + ".sub")} testId="context-gateway"
    end={<Tag dot tone={status === "verified" ? "green" : status === "unlinked" ? "gray" : "orange"}>{t(base + "." + status)}</Tag>}>
    <div className="v2-form" aria-busy={busy}>
      {feedback && <Alert tone={feedback.ok ? "success" : "error"}>{feedback.text}</Alert>}
      {busy && <Alert>{t(base + ".working")}</Alert>}
      {gw?.gateway_id && <Descriptions items={[
        { label: "Gateway", value: <span className="mono">{gw.gateway_id}</span> },
        { label: "Target", value: <span className="mono">{gw.target_id ?? "—"}</span> },
        { label: t(base + ".owner"), value: t(base + (gw.existing_gateway ? ".reuse" : gw.owned ? ".managed" : ".external")) },
        { label: t(base + ".tools"), value: <span className="mono">{gw.tools.join(" · ")}</span> },
      ]} />}
      {gw?.role_arn && <details>
        <summary>{t(base + ".details")}</summary>
        <p className="mono" style={{ overflowWrap: "anywhere" }}>{gw.role_arn}</p>
        <p className="mono" style={{ overflowWrap: "anywhere" }}>{gw.url}</p>
      </details>}
      {!!gw?.skipped?.length && <Alert tone="warn">{t(base + ".skipped")} {gw.skipped.join(" · ")}</Alert>}
      {gw?.require_user && <Alert tone="warn">{t(base + ".protected")}</Alert>}
      {ac.gateway_projects && <GatewayAdmin key={gw?.revision ?? 0} ac={{ ...ac, gateway: gw }} busy={busy} run={run} />}
    </div>
  </Card>;
}

function GatewayAdmin({ ac, busy, run }: {
  ac: AgentContextDetail;
  busy: boolean;
  run: (change: Omit<ContextGatewayChange, "revision">) => Promise<void>;
}) {
  const { t } = useTranslation();
  const gw = ac.gateway;
  const [mode, setMode] = useState("managed");
  const external = mode === "external";
  const [gateway, setGateway] = useState("");
  const [target, setTarget] = useState("");
  const [tools, setTools] = useState<AgentContextTool[]>(gw?.tools ?? ["AgenticRetrieveStream"]);
  const [visibility, setVisibility] = useState<ContextGateway["visibility"]>(gw?.visibility ?? "admins");
  const [projects, setProjects] = useState(gw?.projects ?? []);
  const [protect, setProtect] = useState(gw?.require_user ?? false);
  const [confirmation, setConfirmation] = useState("");
  const linked = gw?.owned || gw?.gateway_id;
  const refs = ac.binding_count ?? 0;
  const button = (action: Action, options: Partial<ContextGatewayChange> = {}, disabled = false,
                  kind: "primary" | "soft" | "danger" = "soft") => (
    <Button kind={kind} onClick={() => void run({ action, ...options })}
      disabled={busy || disabled} testId={"context-" + action}>{t(base + "." + action)}</Button>
  );
  return <>
    {!linked && <>
      <Field label={t(base + ".setup")}>
        <Select value={mode} ariaLabel={t(base + ".setup")}
          options={["managed", "reuse", "external"].map((value) => ({ value, label: t(base + "." + value) }))}
          onChange={setMode} />
      </Field>
      {mode !== "managed" ? <>
        <Alert>{t(base + (external ? ".linkHint" : ".reuseHint"))}</Alert>
        <Field label="Gateway ID"><input className="v2-input" aria-label="Gateway ID" value={gateway}
          onChange={(e) => setGateway(e.target.value.trim())} /></Field>
        {external && <Field label="Target ID"><input className="v2-input" aria-label="Target ID" value={target}
          onChange={(e) => setTarget(e.target.value.trim())} /></Field>}
      </> : <Alert>{t(base + ".createHint")}</Alert>}
    </>}
    {(!linked || gw?.owned) && <ContextTools approved={CONTEXT_GATEWAY_TOOLS} selected={tools} onChange={setTools} />}
    <div className="v2-row" style={{ flexWrap: "wrap" }}>
      {!linked && !gw?.disabled && (external
        ? button("link", { tools, gateway_id: gateway, target_id: target }, !gateway || !target, "primary")
        : button("create", { tools, ...(mode === "reuse" ? { gateway_id: gateway } : {}) },
          ac.status !== "ACTIVE" || (mode === "reuse" && !gateway), "primary"))}
      {linked && !gw?.disabled && <>
        {gw?.owned && button("sync", { tools }, false, "primary")}
        {gw?.target_id && button("validate")}
        {button("disable", {}, false, "danger")}
      </>}
      {gw?.disabled && !gw.require_user && button("enable", {}, false, "primary")}
    </div>
    {gw && <>
      <strong>{t(base + ".identity")}</strong>
      <Field label={t(base + ".visibility")} hint={t(base + ".impact", { count: refs })}>
        <Select value={visibility} ariaLabel={t(base + ".visibility")} onChange={(v) => setVisibility(v as ContextGateway["visibility"])}
          options={["admins", "selected", "all"].map((value) => ({ value, label: t(base + "." + value) }))} />
      </Field>
      {visibility === "selected" && <div className="v2-row" style={{ flexWrap: "wrap" }}>
        {ac.gateway_projects?.map(({ id, name }) => <label key={id} className="v2-check">
          <input type="checkbox" checked={projects.includes(id)} onChange={(e) =>
            setProjects(e.target.checked ? [...projects, id] : projects.filter((p) => p !== id))} />{name}
        </label>)}
      </div>}
      <label className="v2-check"><input type="checkbox" checked={protect}
        onChange={(e) => setProtect(e.target.checked)} />{t(base + ".requireUser")}</label>
      {protect && <Alert tone="warn">{t(base + ".protected")}</Alert>}
      <div>{button("access", { visibility, projects, require_user: protect },
        visibility === "selected" && !projects.length)}</div>
      {linked && <details>
        <summary>{t(base + ".retire")}</summary>
        <p>{t(base + ".disableHint")}</p>
        {gw.owned ? <>
          <Field label={t(base + (gw.existing_gateway ? ".confirmTarget" : ".confirm"), { id: ac.id })}>
            <input className="v2-input" value={confirmation} aria-label={t(base + ".retire")}
              onChange={(e) => setConfirmation(e.target.value)} />
          </Field>
          {button("delete", { confirm: confirmation }, confirmation !== ac.id, "danger")}
        </> : button("unlink")}
      </details>}
    </>}
  </>;
}
