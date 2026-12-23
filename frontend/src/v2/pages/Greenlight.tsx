import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useSearchParams } from "react-router-dom";

import {
  greenlightApi,
  readGreenlightGateway,
  type GreenlightChange,
  type GreenlightPreview,
  type GreenlightScopeChange,
  type GreenlightScopeInfo,
  type GreenlightScopeRequest,
  type GreenlightStatus,
} from "../../lib/api/greenlight";
import { readerKey } from "../../lib/greenlight";
import { useGreenlightSession } from "../../lib/useGreenlightSession";
import { useProject } from "../../workspace/project-context";
import { useLoad } from "../hooks";
import { Alert, Button, Card, Descriptions, PageHeader, Spin, SubTabs } from "../ui";
import { ChangeCard } from "./greenlight/ChangeCard";
import { GreenlightAllChanges, GreenlightHistoryList, GreenlightNotices } from "./greenlight/History";
import { GreenlightProjectList } from "./greenlight/ProjectList";
import { GreenlightReader, GreenlightReadWorkspace } from "./greenlight/Reader";
import { GreenlightThread } from "./greenlight/Thread";
import "./assistant/assistant.css";
import "./greenlight/greenlight.css";

/**
 * Greenlight — AWS Greenlight for Agents for one gateway (`/v2/greenlight`).
 * `?gateway=<id>` opens it for a gateway the workspace manages with a policy engine
 * attached (the governance page links here); without it, the refund lab's scope in its
 * lab project, and in any other the project's conversations on all gateways. Every
 * change the steward proposes shows here with its exact command, the model's
 * explanation and a one-time code, and runs only when the user confirms it. `?conversation=<id>` reopens a conversation. A member under `members_read` gets
 * the read-only page instead (`GreenlightReader`).
 */
export function V2Greenlight() {
  const { t } = useTranslation();
  const { current } = useProject();
  const project = current?.id ?? null;
  const [params] = useSearchParams();
  const gatewayId = params.get("gateway");
  const status = useLoad(() => greenlightApi.status(project), `greenlight:${project}`);
  const desc = readerKey(`v2.greenlight.${gatewayId ? "descGateway" : "desc"}`, !!status.data?.read_only);
  return (
    <div data-testid="v2-greenlight">
      <PageHeader title={t("v2.greenlight.title")} desc={t(desc, { gateway: gatewayId })} />
      {status.loading && !status.data ? (
        <Spin />
      ) : status.error ? (
        <Alert tone="error" action={<Button size="sm" onClick={status.reload}>{t("v2.common.retry")}</Button>}>
          {status.error}
        </Alert>
      ) : status.data ? (
        <GreenlightGate status={status.data} project={project} gatewayId={gatewayId} />
      ) : null}
    </div>
  );
}

/** What the page shows before a conversation can start. */
export function GreenlightGate({
  status,
  project,
  gatewayId,
}: {
  status: GreenlightStatus;
  project: string | null;
  gatewayId?: string | null;
}) {
  const { t } = useTranslation();
  if (!status.enabled) {
    return <Alert tone="info"><span data-testid="greenlight-disabled">{t("v2.greenlight.disabled")}</span></Alert>;
  }
  if (status.restricted) {
    return <Alert tone="info"><span data-testid="greenlight-admin-only">{t("v2.greenlight.adminOnly")}</span></Alert>;
  }
  if (status.read_only) {
    return <GreenlightReader gatewayId={gatewayId} refundLab={status.refund_lab} project={project} />;
  }
  const isolation = status.isolation;
  if (isolation?.configured && !isolation.ready) {
    // the history still reads; the backend refuses every turn and confirmation
    return (
      <>
        <Alert tone="error">
          <span data-testid="greenlight-isolation-unavailable">
            {t("v2.greenlight.isolationUnavailable", { reason: isolation.reason ?? "?" })}
          </span>
        </Alert>
        <GreenlightGate status={{ ...status, isolation: undefined }} project={project} gatewayId={gatewayId} />
      </>
    );
  }
  const plugin = status.plugin;
  if (plugin && !plugin.usable) {
    return (
      <Alert tone="error">
        <span data-testid="greenlight-plugin-unverified">
          {t("v2.greenlight.pluginUnverified", { version: plugin.version ?? "?", expected: plugin.expected_version })}
        </span>
      </Alert>
    );
  }
  if (plugin && !plugin.verified) {
    return (
      <>
        <Alert tone="warn">
          <span data-testid="greenlight-plugin-allowed">
            {t("v2.greenlight.pluginAllowedUnverified", { version: plugin.version ?? "?", expected: plugin.expected_version })}
          </span>
        </Alert>
        <GreenlightGate status={{ ...status, plugin: null }} project={project} gatewayId={gatewayId} />
      </>
    );
  }
  if (!status.installed) {
    return (
      <Alert tone="warn" action={<a className="v2-link" href="/agents/new">{t("v2.greenlight.openPresets")}</a>}>
        <span data-testid="greenlight-not-installed">{t("v2.greenlight.notInstalled")}</span>
      </Alert>
    );
  }
  const note = status.members_read ? (
    <div className="v2-greenlight-notice">
      <Alert tone="info"><span data-testid="greenlight-members-read">{t("v2.greenlight.membersRead")}</span></Alert>
    </div>
  ) : null;
  if (gatewayId) return <>{note}<GatewayScope key={gatewayId} gatewayId={gatewayId} project={project} /></>;
  if (status.refund_lab) {
    return <>{note}<GreenlightScoped scope={status.refund_lab} request={{ kind: "refund_lab" }} project={project} /></>;
  }
  return (
    <>
      {note}
      <div className="v2-greenlight-notice">
        <Alert tone="info" action={<a className="v2-link" href="/v2/governance">{t("v2.greenlight.openGovernance")}</a>}>
          <span data-testid="greenlight-pick-gateway">{t("v2.greenlight.projectList.start")}</span>
        </Alert>
      </div>
      <GreenlightProjectList project={project} />
    </>
  );
}

/** The gateway as it is now. When Greenlight cannot act on it any more, a conversation the
 *  URL names is still read from the ledger, read-only; a failed read is offered again. */
function GatewayScope({ gatewayId, project }: { gatewayId: string; project: string | null }) {
  const { t } = useTranslation();
  const [params] = useSearchParams();
  const gateway = useLoad(() => readGreenlightGateway(gatewayId, project), `greenlight-gw:${project}:${gatewayId}`);
  const governance = (
    <a className="v2-link" href={`/v2/governance?view=gateway&gateway=${encodeURIComponent(gatewayId)}`}>
      {t("v2.greenlight.openGovernance")}
    </a>
  );
  if (gateway.loading && !gateway.data) return <Spin />;
  if (gateway.error || !gateway.data) {
    return (
      <Alert
        tone="warn"
        action={<>
          <Button size="sm" onClick={gateway.reload} testId="greenlight-scope-retry">{t("v2.common.retry")}</Button>{" "}
          {governance}
        </>}
      >
        <span data-testid="greenlight-scope-error">{gateway.error}</span>
      </Alert>
    );
  }
  const request = { kind: "gateway" as const, gateway_id: gatewayId };
  if (gateway.data.scope) return <GreenlightScoped scope={gateway.data.scope} request={request} project={project} />;
  if (!params.get("conversation")) {
    return (
      <Alert tone="warn" action={governance}>
        <span data-testid="greenlight-scope-error">{gateway.data.gone}</span>
      </Alert>
    );
  }
  return (
    <>
      <div className="v2-greenlight-notice">
        <Alert tone="warn" action={governance}>
          <span data-testid="greenlight-gateway-gone">{t("v2.greenlight.gatewayGone")} {gateway.data.gone}</span>
        </Alert>
      </div>
      <GreenlightReadWorkspace request={request} project={project} gatewayGone />
    </>
  );
}

/** Why the preview cannot be used here — said before any call fails. */
export function PreviewNotice({ preview }: { preview: GreenlightPreview }) {
  const { t } = useTranslation();
  if (preview.usable) return null;
  const reason = !preview.region_supported
    ? t("v2.greenlight.preview.region", { region: preview.region, regions: preview.regions.join(", ") })
    : preview.account_allowlisted === false
      ? t("v2.greenlight.preview.notListed", { account: preview.account })
      : t("v2.greenlight.preview.denied", { account: preview.account });
  return (
    <div style={{ marginBottom: 16 }}>
      <Alert tone="warn"><span data-testid="greenlight-preview-unavailable">{reason}</span></Alert>
    </div>
  );
}

function GreenlightScoped({
  scope,
  request,
  project,
}: {
  scope: GreenlightScopeInfo;
  request: GreenlightScopeRequest;
  project: string | null;
}) {
  return (
    <>
      <PreviewNotice preview={scope.preview} />
      <GreenlightWorkspace scope={scope} request={request} project={project} />
    </>
  );
}

export function GreenlightFactsCard({ scope }: { scope: GreenlightScopeInfo }) {
  const { t } = useTranslation();
  const f = scope.facts;
  return (
    <Card title={t("v2.greenlight.factsTitle")} sub={t("v2.greenlight.factsSub")} testId="greenlight-facts">
      <Descriptions
        one
        items={[
          { label: t("v2.greenlight.facts.scope"), value: t(`v2.greenlight.scopeKind.${f.scope}`) },
          { label: t("v2.greenlight.facts.model"), value: <span className="mono">{scope.model_id}</span> },
          { label: t("v2.greenlight.facts.region"), value: <span className="mono">{f.region}</span> },
          { label: t("v2.greenlight.facts.gateway"), value: <span className="mono">{f.gateway_id}</span> },
          { label: t("v2.greenlight.facts.engine"), value: <span className="mono">{f.policy_engine_arn}</span> },
          { label: t("v2.greenlight.facts.dashboard"), value: <span className="mono">{f.dashboard}</span> },
          {
            label: t("v2.greenlight.facts.results"),
            value: <span className="mono">{`s3://${f.results_bucket}/${f.results_key_prefix}`}</span>,
          },
        ]}
      />
    </Card>
  );
}

function GreenlightWorkspace({
  scope,
  request,
  project,
}: {
  scope: GreenlightScopeInfo;
  request: GreenlightScopeRequest;
  project: string | null;
}) {
  const { t } = useTranslation();
  const {
    conversationId, conversation, rows, changes, input, setInput, busy, error, acting, cardError,
    start, send, decide, history, allChanges, loadAllChanges, select, remove,
  } = useGreenlightSession(request, project);
  const [tab, setTab] = useState<"conversation" | "all">("conversation");
  const readOnly = conversation?.read_only ?? false;
  const showTab = (next: "conversation" | "all") => {
    setTab(next);
    if (next === "all") void loadAllChanges();
  };

  return (
    <div className="v2-greenlight-grid">
      <div>
        <Card
          title={t("v2.greenlight.history.title")}
          end={
            <Button size="sm" disabled={!scope.preview.usable} onClick={start} testId="greenlight-new">
              {t("v2.greenlight.newConversation")}
            </Button>
          }
          testId="greenlight-history-card"
        >
          <GreenlightHistoryList history={history} currentId={conversationId} onOpen={select} onDelete={remove} />
        </Card>
        <Card title={t("v2.greenlight.threadTitle")} testId="greenlight-thread-card">
          {error && <div style={{ marginBottom: 12 }}><Alert tone="error">{error}</Alert></div>}
          <GreenlightNotices conversation={conversation} history={history} />
          {!conversationId ? (
            <div className="v2-muted" data-testid="greenlight-start">{t("v2.greenlight.startHint")}</div>
          ) : !conversation ? (
            <Spin />
          ) : (
            <GreenlightThread
              rows={rows}
              busy={busy}
              input={input}
              disabled={(conversation.busy && !busy) || !scope.preview.usable || readOnly}
              onInput={setInput}
              onSend={() => void send()}
            />
          )}
        </Card>
      </div>
      <div>
        <Card title={t("v2.greenlight.changesTitle")} sub={t("v2.greenlight.changesSub")} testId="greenlight-changes">
          <SubTabs
            value={tab}
            tabs={[
              { value: "conversation", label: t("v2.greenlight.history.tabConversation") },
              { value: "all", label: t("v2.greenlight.history.tabAll") },
            ]}
            onChange={showTab}
          />
          {tab === "conversation" ? (
            <GreenlightChanges
              changes={changes}
              acting={acting}
              cardError={cardError}
              readOnly={readOnly}
              onConfirm={(c, code) => void decide(c, "confirm", code)}
              onReject={(c) => void decide(c, "reject")}
            />
          ) : (
            <GreenlightAllChanges
              changes={allChanges as GreenlightScopeChange[] | null}
              onOpen={(id) => { select(id); setTab("conversation"); }}
            />
          )}
        </Card>
        <GreenlightFactsCard scope={scope} />
      </div>
    </div>
  );
}

export function GreenlightChanges({
  changes,
  acting,
  cardError,
  readOnly = false,
  onConfirm,
  onReject,
}: {
  changes: GreenlightChange[];
  acting: { id: string; kind: "confirm" | "reject" } | null;
  cardError: { id: string; message: string } | null;
  readOnly?: boolean;
  onConfirm: (change: GreenlightChange, code: string) => void;
  onReject: (change: GreenlightChange) => void;
}) {
  const { t } = useTranslation();
  if (changes.length === 0) {
    return <div className="v2-muted" data-testid="greenlight-no-changes">{t("v2.greenlight.noChanges")}</div>;
  }
  return (
    <div className="v2-greenlight-changes">
      {changes.map((c) => (
        <ChangeCard
          key={c.id}
          change={c}
          busy={acting?.id === c.id ? acting.kind : null}
          error={cardError?.id === c.id ? cardError.message : null}
          readOnly={readOnly}
          onConfirm={(code) => onConfirm(c, code)}
          onReject={() => onReject(c)}
        />
      ))}
    </div>
  );
}
