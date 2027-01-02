import { Download, Plus } from "lucide-react";
import { useEffect, useMemo } from "react";
import { useTranslation } from "react-i18next";
import { Link, useNavigate, useSearchParams } from "react-router-dom";

import { useAuth } from "../../auth/auth-context";
import { useWorkspace } from "../../workspace/workspace-context";
import { DetailsHiddenNote } from "../../components/DetailsHiddenNote";
import { methodLabel } from "../../components/methodChipMeta";
import {
  type AgentInfo,
  type AgentVersionsInfo,
  api,
  type AgentContextRef,
  type ContextLayerRef,
  type DeploymentInfo,
  errorMessage,
  type InboundAuth,
  type JobInfo,
  type RuntimeConfigInput,
  type StageInfo,
} from "../../lib/api";
import {
  EDIT_HINT_KEY,
  EDIT_LABEL_KEY,
  useAgentActions as useSharedAgentActions,
  useAgentDetail,
  useAgentPermissions,
  useDeployProgress,
} from "../../lib/agent-admin";
import { bearerInvokeUrl, inboundCapable } from "../../lib/inbound-auth";
import { cpuArchitectureOf, platformVersionOf, runtimeConfigSupported } from "../../lib/runtime-config";
import { useAgentProjectPick } from "../../lib/useAgentProjectPick";
import { creatorLabel, fmtTime } from "../format";
import { AgentIdentity } from "./agents/AgentIdentity";
import { AgentSource } from "./agents/AgentSource";
import { InboundSwitchCard } from "./agents/InboundAuthFields";
import { RuntimeLogsCard } from "./agents/RuntimeLogsCard";
import { evaluateAgentPath } from "./tasks/urls";
import { AgentWizard } from "./agents/AgentWizard";
import { ProjectField } from "./agents/ProjectCard";
import { ExternalEntryCard } from "./agents/ExternalEntryCard";
import { IntegrationCard } from "./agents/IntegrationCard";
import { MountsCard } from "./agents/MountsCard";
import { ReleaseCard } from "./agents/ReleaseCard";
import { RowMenu } from "./agents/RowMenu";
import { SnapshotsCard } from "./agents/SnapshotsCard";
import { agentStatusLabel, awsStatusLabel } from "./agents/statusLabel";
import { StudioAgentSettings } from "./agents/StudioAgentSettings";
import { ToolsCard } from "./agents/ToolsCard";
import { TryChat } from "./agents/TryChat";
import { v2EditPath } from "./agents/classicUrl";
import {
  type AgentsListFilters,
  LIST_DEFAULTS,
  listOnly,
  nextSort,
  parseListParams,
  sortAgents,
  sortState,
  withView,
  writeListParams,
} from "./agents/agentsListParams";
import "./agents/agents.css";
import { useLoad, usePaged, useV2Toast } from "../hooks";
import {
  Alert,
  Button,
  Card,
  type Column,
  Confirm,
  Descriptions,
  FilterSelect,
  FlowHeader,
  Kpi,
  LinkButton,
  PageHeader,
  Pager,
  SearchInput,
  Spin,
  Table,
  Tag,
  type TagTone,
} from "../ui";

type Method = AgentInfo["method"];

const STATUS_TONE: Record<string, TagTone> = {
  active: "green",
  deploying: "blue",
  failed: "red",
  draft: "gray",
};

const STAGE_TONE: Record<StageInfo["status"], TagTone> = {
  succeeded: "green",
  skipped: "gray",
  running: "blue",
  failed: "red",
  pending: "outline",
};

const editPath = v2EditPath;

const EDITABLE_METHODS: Method[] = ["harness", "zip_runtime", "container", "byoc"];
/** Methods the CODE view (`?view=source`) has a source for — `services/agent_source`. */
const SOURCE_METHODS = new Set<string>(["harness", "zip_runtime", "studio", "container", "byoc"]);

/** `?view=edit&id=` — reads the agent fresh, then opens the wizard on its stored spec. */
function AgentEdit({ id }: { id: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [, setParams] = useSearchParams();
  const { data, error, reload } = useLoad(() => api.getAgent(id), `agent-edit:${id}`);
  // a system preset has its own editor
  const elsewhere = data?.system ? editPath(data) : null;
  useEffect(() => {
    if (elsewhere) navigate(elsewhere, { replace: true });
  }, [elsewhere, navigate]);
  const back = () => setParams({ view: "detail", id });
  if (error && !data)
    return (
      <>
        <FlowHeader title={t("v2.common.edit")} onBack={back} />
        <Alert tone="error">
          {error}{" "}
          <button type="button" className="v2-link" onClick={reload}>
            {t("v2.common.retry")}
          </button>
        </Alert>
      </>
    );
  if (!data || elsewhere) return <Spin />;
  // the canvas is retired: its agents get a settings page over the stored code
  if (data.method === "studio") return <StudioAgentSettings key={id} agent={data} />;
  const blocked = !EDITABLE_METHODS.includes(data.method)
    ? t("v2.agents.wizard.editUnsupported")
    : data.status === "deploying"
      ? t("apiErrors.agent.deploy_in_progress", "a deployment is already in progress for this agent")
      : null;
  if (blocked)
    return (
      <>
        <FlowHeader title={t("v2.agents.wizard.editTitle", { name: data.display_name || data.name })} onBack={back} />
        <Alert tone="warn">{blocked}</Alert>
      </>
    );
  return <AgentWizard key={id} edit={data} />;
}

/** The platform revision (one per (re)publish): the list carries it as
 *  `revision`, the single-agent read as its `deployments` history. An imported
 *  runtime shows its AWS version instead. */
function versionLabel(agent: AgentInfo): string {
  if (agent.method === "discovered_runtime") return agent.version ? `v${agent.version}` : "—";
  const revision = agent.revision ?? agent.deployments?.length;
  return revision ? String(revision) : "—";
}

/** Delete / convert confirmations shared by the list and the detail page. */
function useAgentActions(onDone: (action: "deleted" | "converted", agent: AgentInfo) => void) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const { pending, busy, askDelete, askConvert, cancel, confirm } = useSharedAgentActions({
    onDeleted: (agent) => {
      toast("success", t("v2.agents.deleted", { name: agent.display_name || agent.name }));
      onDone("deleted", agent);
    },
    onConverted: (agent) => {
      toast("success", t("v2.agents.convertStarted", { name: agent.name }));
      onDone("converted", agent);
    },
    onError: (err) => toast("error", errorMessage(err)),
  });

  const external = pending?.agent.method === "discovered_runtime";
  // the twin a conversion creates is a NEW agent: it names its business project (#356)
  const converting = pending?.kind === "convert";
  const project = useAgentProjectPick("agents.convert", converting);
  const dialog = (
    <Confirm
      open={pending !== null}
      title={
        pending?.kind === "convert"
          ? t("v2.agents.convertTitle")
          : external
            ? t("v2.agents.removeTitle")
            : t("v2.agents.deleteTitle")
      }
      body={
        <>
          {t(
            pending?.kind === "convert"
              ? "v2.agents.convertBody"
              : external
                ? "v2.agents.removeBody"
                : "v2.agents.deleteBody",
            { name: pending?.agent.display_name || pending?.agent.name || "" },
          )}
          {converting && (
            <div style={{ marginTop: 16 }}>
              <ProjectField pick={project} />
            </div>
          )}
        </>
      }
      confirmLabel={
        pending?.kind === "convert"
          ? t("v2.agents.convert")
          : external
            ? t("v2.agents.remove")
            : t("v2.common.delete")
      }
      danger={pending?.kind === "delete"}
      busy={busy}
      confirmDisabled={converting && !project.projectId}
      onConfirm={() => void confirm(converting ? project.projectId : undefined)}
      onClose={cancel}
    />
  );
  return { askDelete, askConvert, dialog };
}

// ─── list ──────────────────────────────────────────────────────────────────
function AgentList() {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const { can } = useAuth();
  const perms = useAgentPermissions();
  const { data, loading, error, reload } = useLoad(() => api.listAgents(), "agents");
  const actions = useAgentActions(() => reload());
  const { lockTitle } = perms;
  const statusLabel = (s: string) => agentStatusLabel(s, t);
  // filters live in the URL (defaults omitted) so Back from a detail and a reload keep them
  const { method, status, q, sort } = parseListParams(params);

  const agents = useMemo(() => data?.agents ?? [], [data]);
  // a filter from the URL stays pickable (and labelled) even when no agent matches it
  const methods = useMemo(
    () => [...new Set([...agents.map((a) => a.method), ...(method ? [method] : [])])].sort(),
    [agents, method],
  );
  const statuses = useMemo(
    () => [...new Set([...agents.map((a) => a.status), ...(status ? [status] : [])])].sort(),
    [agents, status],
  );
  const rows = useMemo(() => {
    const needle = q.trim().toLowerCase();
    return agents.filter((a) => {
      if (method && a.method !== method) return false;
      if (status && a.status !== status) return false;
      return !needle || `${a.display_name ?? ""} ${a.name} ${a.id}`.toLowerCase().includes(needle);
    });
  }, [agents, method, status, q]);
  const sorted = useMemo(() => sortAgents(rows, sort, i18n.language), [rows, sort, i18n.language]);
  const paged = usePaged(sorted, 12);
  const filter = (patch: Partial<AgentsListFilters>) => {
    setParams((prev) => writeListParams(prev, { ...parseListParams(prev), ...patch }), { replace: true });
    paged.setPage(1);
  };
  const count = (s: string) => agents.filter((a) => a.status === s).length;

  // a deploy in flight moves on its own: refresh the list until it settles
  const deploying = agents.some((a) => a.status === "deploying");
  useEffect(() => {
    if (!deploying) return;
    const timer = window.setInterval(reload, 5000);
    return () => window.clearInterval(timer);
  }, [deploying, reload]);

  // which of them had a link, a channel or a key and do not answer it; a failed read tags none
  const paused = useLoad(() => api.pausedExternalEntries(), `external-entries:${agents.length}:${deploying}`);
  const pausedEntries = new Set(paused.data?.paused ?? []);

  // a normal (pushed) navigation: browser Back returns to this filtered list
  const open = (a: AgentInfo) => setParams((prev) => withView(prev, "detail", a.id));

  const columns: Column<AgentInfo>[] = [
    {
      key: "name",
      title: t("v2.agents.colName"),
      sortable: true,
      render: (a) => (
        <>
          <span className="v2-row" style={{ flexWrap: "nowrap" }}>
            <LinkButton onClick={() => open(a)} testId={`v2-agent-${a.name}`}>
              {a.display_name || a.name}
            </LinkButton>
            {a.system && (
              <Tag tone="outline" title={t("v2.agents.systemHint")}>
                {t("v2.agents.system")}
              </Tag>
            )}
            {a.old_template && (
              <Tag tone="orange" title={t("externalEntry.oldTemplate.notice")}>{t("externalEntry.oldTemplate.tag")}</Tag>
            )}
            {pausedEntries.has(a.id) && (
              <Tag tone="red" title={t("externalEntry.pausedTagHint")}>{t("externalEntry.pausedTag")}</Tag>
            )}
          </span>
          <span className="sub mono">{a.display_name ? `${a.name} · ${a.id}` : a.id}</span>
        </>
      ),
    },
    {
      key: "method",
      title: t("v2.agents.colMethod"),
      render: (a) => <Tag tone="outline">{methodLabel(a.method)}</Tag>,
    },
    {
      key: "status",
      title: t("v2.agents.colStatus"),
      render: (a) => (
        <>
          <Tag tone={STATUS_TONE[a.status] ?? "gray"} dot>
            {statusLabel(a.status)}
          </Tag>
          {/* the masked sentence only; the detail page has the whole error */}
          {a.status === "failed" && a.error_summary && (
            <div className="v2-fluid">
              <span className="v2-agents-why" title={a.error_summary}>
                {a.error_summary}
              </span>
            </div>
          )}
        </>
      ),
    },
    { key: "version", title: t("v2.agents.colVersion"), render: (a) => <span className="mono">{versionLabel(a)}</span> },
    { key: "creator", title: t("v2.common.creator"), render: (a) => creatorLabel(a) },
    { key: "updated", title: t("v2.agents.colUpdated"), sortable: true, className: "nowrap", render: (a) => fmtTime(a.updated_at) },
    {
      key: "ops",
      title: t("v2.common.actions"),
      className: "right",
      render: (a) => (
        <div className="v2-agents-ops">
          {a.invoke_capability.eligible && (
            <LinkButton onClick={() => navigate(`/v2/chat?agent=${a.id}`)}>{t("v2.agents.chat")}</LinkButton>
          )}
          <RowMenu
            agent={a}
            perms={perms}
            lockTitle={lockTitle}
            run={{
              edit: () => navigate(editPath(a)),
              convert: () => actions.askConvert(a),
              delete: () => actions.askDelete(a),
            }}
          />
        </div>
      ),
    },
  ];

  return (
    <>
      <PageHeader title={t("v2.agents.title")} desc={t("v2.agents.desc")} />
      {perms.locked && (
        <Alert tone="warn">
          <span data-testid="v2-agents-prod-locked">{lockTitle}</span>
        </Alert>
      )}
      <div className="v2-kpis">
        <Kpi label={t("v2.agents.kpiTotal")} value={data ? agents.length : "—"} testId="v2-agents-kpi-total" />
        <Kpi label={statusLabel("active")} value={data ? count("active") : "—"} tone="good" />
        <Kpi label={statusLabel("deploying")} value={data ? count("deploying") : "—"} />
        <Kpi label={statusLabel("failed")} value={data ? count("failed") : "—"} tone={count("failed") ? "bad" : undefined} />
      </div>
      <Card>
        <div className="v2-toolbar">
          <Button onClick={reload}>{t("v2.common.refresh")}</Button>
          <Button
            kind="primary"
            onClick={() => setParams({ view: "new" })}
            disabled={!can("agents.deploy") || perms.locked}
            title={lockTitle ?? (can("agents.deploy") ? undefined : t("v2.agents.noPermission"))}
            testId="v2-agent-new"
          >
            <Plus size={14} aria-hidden="true" />
            {t("v2.agents.new")}
          </Button>
          <Button onClick={() => navigate("/agents/import")} disabled={perms.locked} title={lockTitle}>
            <Download size={14} aria-hidden="true" />
            {t("v2.agents.import")}
          </Button>
          <FilterSelect
            label={t("v2.agents.colMethod")}
            value={method}
            allLabel={t("v2.common.all")}
            onChange={(v) => filter({ method: v as AgentsListFilters["method"] })}
            options={methods.map((m) => ({ value: m, label: methodLabel(m) }))}
          />
          <FilterSelect
            label={t("v2.agents.colStatus")}
            value={status}
            allLabel={t("v2.common.all")}
            onChange={(v) => filter({ status: v as AgentsListFilters["status"] })}
            options={statuses.map((s) => ({ value: s, label: statusLabel(s) }))}
          />
          <div className="end">
            <SearchInput value={q} onChange={(v) => filter({ q: v })} placeholder={t("v2.agents.search")} testId="v2-agents-search" />
            <span className="v2-count">{t("v2.common.total", { count: rows.length })}</span>
          </div>
        </div>
        <Table
          columns={columns}
          rows={paged.slice}
          rowKey={(a) => a.id}
          loading={loading}
          error={error}
          onRetry={reload}
          empty={
            agents.length ? (
              <>
                {t("v2.agents.noMatch")}
                <div className="v2-agents-clear">
                  <LinkButton onClick={() => filter({ ...LIST_DEFAULTS, sort })} testId="v2-agents-clear">
                    {t("v3.ux.clearFilters")}
                  </LinkButton>
                </div>
              </>
            ) : (
              t("v2.agents.empty")
            )
          }
          sort={sortState(sort)}
          onSort={(key) => filter({ sort: nextSort(sort, key) })}
          testId="v2-agents-table"
        />
        <Pager page={paged.page} pages={paged.pages} total={paged.total} onPage={paged.setPage} />
      </Card>
      {actions.dialog}
    </>
  );
}

// ─── detail ────────────────────────────────────────────────────────────────
function DeployProgress({
  deployment,
  job,
  method,
}: {
  deployment: DeploymentInfo;
  job: JobInfo | null;
  method: string;
}) {
  const { t } = useTranslation();
  const { failed, inFlight, elapsed, progressKey } = useDeployProgress(deployment, method);
  return (
    <Card
      title={t("v2.agents.deployTitle")}
      sub={deployment.job_id ? `job ${deployment.job_id.slice(0, 8)}` : undefined}
      testId="v2-agent-deploy"
    >
      {inFlight && (
        <p className="v2-deploy-line" data-testid="v2-agent-progress-line">
          <span>{t(`v2.agents.progress.${progressKey}`)}</span>
          {elapsed && <span className="elapsed">{t("v2.agents.progress.elapsed", { time: elapsed })}</span>}
        </p>
      )}
      {!inFlight && !failed && elapsed && deployment.status === "succeeded" && (
        <p className="v2-deploy-line">
          <span>{t("v2.agents.progress.done", { time: elapsed })}</span>
        </p>
      )}
      {failed && (
        <Alert tone="error">
          {t("v2.agents.progress.failed")}
        </Alert>
      )}
      {/* technical detail is collapsed unless the deploy failed */}
      <details className="v2-deploy-details" key={failed ? "failed" : "ok"} open={failed} data-testid="v2-agent-technical">
        <summary>{t("v2.agents.progress.technical")}</summary>
        <div className="v2-stages">
          {deployment.stages.map((s, i) => (
            <div key={s.name} className={`v2-stage ${s.status}`}>
              <span className="n">{s.status === "succeeded" || s.status === "skipped" ? "✓" : s.status === "failed" ? "✕" : i + 1}</span>
              <div className="b">
                <div className="t">
                  {t(`create.stages.${s.name}`, { defaultValue: s.name })}
                  <Tag tone={STAGE_TONE[s.status]}>{t(`v2.agents.stage.${s.status}`)}</Tag>
                </div>
                <div className="d">{s.detail || "—"}</div>
              </div>
            </div>
          ))}
        </div>
        {job?.error && <Alert tone="error">{job.error}<DetailsHiddenNote of={job} /></Alert>}
        <h3 className="v2-sub-title">{t("v2.agents.logTitle")}</h3>
        <pre className="v2-pre" data-testid="v2-agent-log">
          {job?.events.length
            ? job.events.map((e) => `${e.ts.slice(11, 19)}  ${e.stage.padEnd(9)} ${e.msg}`).join("\n")
            : t("v2.agents.logEmpty")}
        </pre>
      </details>
    </Card>
  );
}

function VersionsCard({ agentId }: { agentId: string }) {
  const { t } = useTranslation();
  const { data, loading, error } = useLoad<AgentVersionsInfo>(() => api.agentVersions(agentId), `versions:${agentId}`);
  return (
    <Card
      title={t("v2.agents.versionsTitle")}
      sub={data ? t("v2.agents.versionsSub", { latest: data.latest_version ?? "—", ledger: data.ledger_version ?? "—" }) : undefined}
      testId="v2-agent-versions"
    >
      {loading ? (
        <Spin />
      ) : error ? (
        <Alert tone="warn">{error}</Alert>
      ) : data ? (
        <div className="v2-grid-2">
          <Table
            columns={[
              { key: "v", title: t("v2.agents.colVersion"), render: (r) => <span className="mono">{r.version ?? "—"}</span> },
              {
                key: "s",
                title: t("v2.agents.colStatus"),
                render: (r) => <span title={r.status ?? undefined}>{awsStatusLabel(r.status, t)}</span>,
              },
              { key: "u", title: t("v2.agents.colUpdated"), className: "nowrap", render: (r) => fmtTime(r.last_updated_at) },
            ]}
            rows={data.versions}
            rowKey={(r) => String(r.version)}
            density="dense"
          />
          <Table
            columns={[
              { key: "n", title: t("v2.agents.endpoint"), render: (r) => <span className="mono">{r.name ?? "—"}</span> },
              {
                key: "v",
                title: t("v2.agents.liveVersion"),
                render: (r) => (
                  <span className="mono">
                    {r.live_version ?? "—"}
                    {r.target_version && r.target_version !== r.live_version ? ` → ${r.target_version}` : ""}
                  </span>
                ),
              },
              {
                key: "s",
                title: t("v2.agents.colStatus"),
                render: (r) => <span title={r.failure_reason ?? r.status ?? undefined}>{awsStatusLabel(r.status, t)}</span>,
              },
            ]}
            rows={data.endpoints}
            rowKey={(r) => String(r.name)}
            density="dense"
          />
        </div>
      ) : null}
    </Card>
  );
}

interface ByocSummary {
  artifact_kind?: string;
  image_uri?: string | null;
  entrypoint?: string | null;
  allowed_models?: string[];
}

function AgentDetail({ id }: { id: string }) {
  const { t } = useTranslation();
  const { current: workspace } = useWorkspace();
  const navigate = useNavigate();
  const [, setParams] = useSearchParams();
  const perms = useAgentPermissions();
  const { can } = useAuth();
  const { agent, job, error, deploying, reload } = useAgentDetail(id);
  const actions = useAgentActions((action, target) => {
    if (action === "deleted") setParams((prev) => listOnly(prev));
    else setParams((prev) => withView(prev, "detail", target.id));
  });

  if (error && !agent) {
    return (
      <>
        <FlowHeader title={id} onBack={() => setParams((prev) => listOnly(prev))} />
        <Alert tone="error">{error}</Alert>
      </>
    );
  }
  if (!agent) return <Spin />;

  const spec = (agent.spec ?? {}) as Record<string, unknown>;
  const deployment = agent.deployments?.[0] ?? agent.deployment ?? null;
  const contextRef = spec.context_layer as ContextLayerRef | null | undefined;
  const agentContextRef = spec.agent_context as AgentContextRef | null | undefined;
  const source = spec.source_harness as { agent_name?: string } | undefined;
  const notes = (spec.conversion_notes as Record<string, string> | undefined) ?? {};
  const byoc = agent.method === "byoc" ? ((spec.byoc as ByocSummary | undefined) ?? null) : null;
  const hasResource = !!agent.arn && agent.method !== "discovered_runtime";
  // 评估 entry: a running agent opens the one-off create form with itself preselected
  const evalEntry = can("eval.run") && agent.status === "active";

  return (
    <>
      <FlowHeader
        title={
          <span className="v2-row">
            {agent.display_name || agent.name}
            {agent.display_name && (
              <span className="mono" style={{ color: "var(--v2-ink-3)", fontSize: 13, fontWeight: 400 }}>
                {agent.name}
              </span>
            )}
            <Tag tone={STATUS_TONE[agent.status] ?? "gray"} dot>
              {agentStatusLabel(agent.status, t)}
            </Tag>
          </span>
        }
        onBack={() => setParams((prev) => listOnly(prev))}
        end={
          <>
            <Button onClick={() => reload()}>{t("v2.common.refresh")}</Button>
            {agent.invoke_capability.eligible && (
              <Button onClick={() => navigate(`/v2/chat?agent=${agent.id}`)}>{t("v2.agents.chat")}</Button>
            )}
            <Button onClick={() => navigate("/v2/observability")}>{t("v2.agents.observability")}</Button>
            {evalEntry && (
              <Button
                onClick={() => navigate(evaluateAgentPath(agent.id))}
                title={t("v2.agents.evaluateHint")}
                testId="v2-agent-evaluate"
              >
                {t("v2.agents.evaluate")}
              </Button>
            )}
            {agent.method !== "discovered_runtime" && (
              <Button onClick={() => setParams((prev) => withView(prev, "identity", agent.id))} testId="v2-agent-identity-open">
                {t("v2.agents.identity.open")}
              </Button>
            )}
            {SOURCE_METHODS.has(agent.method) && agent.status !== "deleted" && (
              <Button onClick={() => setParams((prev) => withView(prev, "source", agent.id))} testId="v2-agent-source-open">
                {t("v2.agents.source.open")}
              </Button>
            )}
            {perms.canConvert(agent) && (
              <Button onClick={() => actions.askConvert(agent)} disabled={perms.locked} title={perms.lockTitle}>
                {t("v2.agents.convert")}
              </Button>
            )}
            {perms.canDelete(agent) && (
              <Button
                kind="danger"
                onClick={() => actions.askDelete(agent)}
                disabled={perms.locked}
                title={perms.lockTitle}
              >
                {agent.method === "discovered_runtime" ? t("v2.agents.remove") : t("v2.common.delete")}
              </Button>
            )}
            {perms.canEdit(agent) && (
              <Button
                kind="primary"
                onClick={() => navigate(editPath(agent))}
                disabled={perms.locked}
                title={perms.lockTitle ?? t(EDIT_HINT_KEY)}
                testId="v2-agent-edit"
              >
                {t(EDIT_LABEL_KEY)}
              </Button>
            )}
          </>
        }
      />
      {agent.status === "failed" && agent.error && <Alert tone="error">{agent.error}<DetailsHiddenNote of={agent} /></Alert>}
      {agent.old_template && agent.status !== "deleted" && <Alert tone="warn">{t("externalEntry.oldTemplate.notice")}</Alert>}
      {agent.system && (
        <Alert>
          {t("v2.agents.systemNote", { label: agent.system.label, version: agent.system.skill_version ?? "—" })}
        </Alert>
      )}
      <Card title={t("v2.agents.basic")} testId="v2-agent-basic">
        <Descriptions
          items={[
            { label: t("v2.agents.wizard.displayName"), value: agent.display_name || "—" },
            { label: t("v2.agents.wizard.resourceName"), value: <span className="mono">{agent.name}</span> },
            { label: "ID", value: <span className="mono">{agent.id}</span> },
            {
              label: t("v2.agents.colMethod"),
              value: <Tag tone="outline">{methodLabel(agent.method)}</Tag>,
            },
            { label: t("v2.agents.colVersion"), value: <span className="mono">{versionLabel(agent)}</span> },
            { label: t("v2.agents.model"), value: spec.model_id ? <span className="mono">{String(spec.model_id)}</span> : "—" },
            {
              label: t("v2.agents.protocol"),
              value: String(spec.protocol ?? "http").toUpperCase(),
            },
            ...(runtimeConfigSupported(agent.method) ? [{
              label: t("v2.agents.platformVersion"),
              value: <PlatformVersionValue config={spec.runtime_config as RuntimeConfigInput | null | undefined} />,
            }, {
              label: t("v2.agents.cpuArchitecture"),
              value: <span className="mono">{cpuArchitectureOf(spec.runtime_config as RuntimeConfigInput | null | undefined)}</span>,
            }] : []),
            { label: t("v2.common.creator"), value: creatorLabel(agent) },
            { label: t("v2.common.createdAt"), value: fmtTime(agent.created_at) },
            { label: t("v2.agents.colUpdated"), value: fmtTime(agent.updated_at) },
            {
              label: t("v2.agents.registryRecord"),
              value: agent.registry_record_id ? (
                <Link to="/v2/registry" className="mono">
                  {agent.registry_record_id}
                </Link>
              ) : (
                "—"
              ),
            },
            { label: "ARN", value: agent.arn ? <span className="mono">{agent.arn}</span> : "—" },
          ]}
        />
      </Card>
      {/* tools, MCP, KBs, skills (projects §18.3-4); an MCP server has none of its own */}
      {spec.protocol !== "mcp" && <ToolsCard agent={agent} />}
      {agent.status === "active" && agent.invoke_capability?.eligible && <TryChat agentId={agent.id} />}
      {deployment && <DeployProgress deployment={deployment} job={job} method={agent.method} />}
      {hasResource && inboundCapable(agent.method, String(spec.protocol ?? "http")) && (
        <InboundSwitchCard
          agentId={agent.id}
          mode={agent.inbound_auth_mode ?? "iam"}
          pinned={((spec.inbound_auth as InboundAuth | null | undefined)?.mode as "iam" | "jwt" | undefined) ?? null}
          capable
          canSwitch={perms.canEdit(agent)}
          busy={deploying}
          jwt={agent.inbound_auth_config?.jwt ?? null}
          invokeUrl={bearerInvokeUrl(agent.arn)}
          onSwitched={() => reload()}
        />
      )}
      {hasResource && agent.status !== "deploying" && <VersionsCard agentId={agent.id} />}
      <RuntimeLogsCard agentId={agent.id} hosted={!!agent.arn} status={agent.status} />
      {agent.method !== "discovered_runtime" && <MountsCard agentId={agent.id} />}
      {agent.method !== "discovered_runtime" && (
        <SnapshotsCard
          agentId={agent.id}
          refreshKey={`${agent.status}:${agent.deployments?.length ?? 0}`}
          canRollback={perms.canEdit(agent) && !perms.locked}
          lockTitle={perms.locked ? perms.lockTitle : undefined}
          onRolledBack={() => reload()}
        />
      )}
      {agent.invoke_capability?.eligible && (
        <ExternalEntryCard
          agentId={agent.id}
          agentName={agent.display_name || agent.name}
          refreshKey={`${agent.status}:${agent.version}:${agent.deployments?.length ?? 0}`}
        />
      )}
      {agent.invoke_capability?.eligible && <IntegrationCard agentId={agent.id} />}
      <ReleaseCard
        agentId={agent.id}
        agentTitle={agent.display_name || agent.name}
        agentStatus={agent.status}
        systemManaged={Boolean(agent.system)}
        currentWorkspaceId={workspace?.id ?? null}
      />
      {byoc && (
        <Card title={t("v2.agents.byocTitle")}>
          <Descriptions
            items={[
              { label: t("v2.agents.byocKind"), value: <span className="mono">{byoc.artifact_kind ?? "—"}</span> },
              { label: t("v2.agents.byocImage"), value: byoc.image_uri ? <span className="mono">{byoc.image_uri}</span> : "—" },
              { label: t("v2.agents.byocEntrypoint"), value: byoc.entrypoint ?? "—" },
              {
                label: t("v2.agents.byocModels"),
                value: byoc.allowed_models?.length ? <span className="mono">{byoc.allowed_models.join(", ")}</span> : "—",
              },
            ]}
          />
        </Card>
      )}
      {source?.agent_name && (
        <Card title={t("v2.agents.convertedTitle")} sub={t("v2.agents.convertedFrom", { name: source.agent_name })}>
          {Object.keys(notes).length ? (
            <Descriptions one items={Object.entries(notes).map(([cap, note]) => ({ label: cap, value: note }))} />
          ) : (
            <span className="v2-muted">—</span>
          )}
        </Card>
      )}
      {agentContextRef?.agent_context_id && (
        <Card title={t("v2.awsContext.wizard.title")} testId="v2-agent-aws-context">
          <Descriptions
            items={[
              { label: t("v2.awsContext.colName"), value: agentContextRef.name || "—" },
              {
                label: t("v2.awsContext.colId"),
                value: (
                  <Link to={`/v2/aws-context?view=detail&id=${encodeURIComponent(agentContextRef.agent_context_id)}`} className="mono">
                    {agentContextRef.agent_context_id}
                  </Link>
                ),
              },
              {
                label: t("v2.awsContext.wizard.tools"),
                value: <span className="mono" data-testid="v2-agent-aws-context-tools">{(agentContextRef.tools ?? ["AgenticRetrieveStream"]).join(" · ")}</span>,
              },
              { label: t("v2.awsContext.wizard.identity"), value: agentContextRef.gateway_id
                ? t("v2.awsContext.gateway.agent") + " · " + agentContextRef.gateway_id
                : t("v2.awsContext.wizard.identityValue") },
              {
                label: t("v2.awsContext.wizard.sources"),
                value: agentContextRef.sources?.length ? (
                  <span className="mono" data-testid="v2-agent-aws-context-sources">
                    {agentContextRef.sources.map((src) => src.arn.split(/[:/]/).slice(-1)[0]).join(" · ")}
                  </span>
                ) : t("v2.awsContext.wizard.sourcesNone"),
              },
              ...(agentContextRef.skipped?.length ? [{
                label: t("v2.awsContext.wizard.skipped"),
                value: <span className="v2-muted" data-testid="v2-agent-aws-context-skipped">{agentContextRef.skipped.join("; ")}</span>,
              }] : []),
            ]}
          />
        </Card>
      )}
      {contextRef?.namespace_id && (
        <Card title={t("v2.contextLayer.wizard.title")} testId="v2-agent-context-layer">
          <Descriptions
            items={[
              { label: t("v2.contextLayer.wizard.namespace"), value: contextRef.namespace_name || "—" },
              { label: t("v2.contextLayer.namespaces.colId"), value: <span className="mono">{contextRef.namespace_id}</span> },
              {
                label: t("v2.contextLayer.wizard.via"),
                value: (
                  <span data-testid="v2-agent-context-via">
                    {t(contextRef.via === "gateway" ? "v2.contextLayer.wizard.viaGateway" : "v2.contextLayer.wizard.viaDirect")}
                  </span>
                ),
              },
              {
                label: t("v2.contextLayer.title"),
                value: <Link to="/v2/context-layer">{t("v2.contextLayer.wizard.module")}</Link>,
              },
            ]}
          />
        </Card>
      )}
      {actions.dialog}
    </>
  );
}

/** Agent management (native V2): list, `?view=detail&id=`, `?view=source&id=` (the
 *  read-only code view), `?view=new` (the creation wizard for Harness / Strands /
 *  other SDK / bring-your-own-code, with
 *  the classic `method=` / `gateway=` / `skill=` prefills) and `?view=edit&id=` (the
 *  same wizard as a re-publish editor, or the settings page of a Studio agent); importing and the system presets open the
 *  classic flows inside the V2 shell. */
export function V2Agents() {
  const [params] = useSearchParams();
  const id = params.get("id");
  const view = params.get("view");
  if (view === "detail" && id) return <AgentDetail key={id} id={id} />;
  if (view === "new") return <AgentWizard />;
  if (view === "edit" && id) return <AgentEdit key={id} id={id} />;
  if (view === "identity" && id) return <AgentIdentity key={id} id={id} />;
  if (view === "source" && id) return <AgentSource key={id} id={id} />;
  return <AgentList />;
}

/** The Runtime platform a stored spec names; V1 is flagged as being retired (GLOSSARY.md). */
function PlatformVersionValue({ config }: { config: RuntimeConfigInput | null | undefined }) {
  const { t } = useTranslation();
  const platform = platformVersionOf(config);
  if (!platform) return <span className="v2-muted">{t("v2.agents.platformUnset")}</span>;
  return (
    <span data-testid="v2-agent-platform-version-value">
      <span className="mono">{platform}</span>
      {platform === "V1" && <> <Tag tone="orange">{t("v2.agents.v1Retiring")}</Tag></>}
    </span>
  );
}
