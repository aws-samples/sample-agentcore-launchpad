import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useSearchParams } from "react-router-dom";

import { errorMessage } from "../../lib/api";
import {
  greenlightApi,
  openGreenlightTurn,
  type GreenlightChange,
  type GreenlightConversation,
  type GreenlightPreview,
  type GreenlightScopeInfo,
  type GreenlightScopeRequest,
  type GreenlightStatus,
} from "../../lib/api/greenlight";
import { sseEvents } from "../../lib/assistant";
import {
  applyTurnEvent,
  GREENLIGHT_CHANGE_POLL_MS,
  isRunning,
  rowsFromTranscript,
  sortChanges,
  upsertChange,
  type GreenlightLiveRow,
  type GreenlightTurnEvent,
} from "../../lib/greenlight";
import { useProject } from "../../workspace/project-context";
import { useLoad } from "../hooks";
import { Alert, Button, Card, Descriptions, PageHeader, Spin } from "../ui";
import { ChangeCard } from "./greenlight/ChangeCard";
import { GreenlightThread } from "./greenlight/Thread";
import "./assistant/assistant.css";
import "./greenlight/greenlight.css";

/**
 * Greenlight — AWS Greenlight for Agents for one gateway (`/v2/greenlight`).
 * `?gateway=<id>` opens it for a gateway the workspace manages with a policy engine
 * attached (the governance page links here); without it, the refund lab's scope in its
 * lab project. Every change the steward proposes shows here with its exact command,
 * the model's explanation and a one-time code, and runs only when the user confirms
 * it. `?conversation=<id>` reopens a conversation.
 */
export function V2Greenlight() {
  const { t } = useTranslation();
  const { current } = useProject();
  const project = current?.id ?? null;
  const [params] = useSearchParams();
  const gatewayId = params.get("gateway");
  const status = useLoad(() => greenlightApi.status(project), `greenlight:${project}`);
  return (
    <div data-testid="v2-greenlight">
      <PageHeader
        title={t("v2.greenlight.title")}
        desc={gatewayId ? t("v2.greenlight.descGateway", { gateway: gatewayId }) : t("v2.greenlight.desc")}
      />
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
  if (!status.installed) {
    return (
      <Alert tone="warn" action={<a className="v2-link" href="/agents/new">{t("v2.greenlight.openPresets")}</a>}>
        <span data-testid="greenlight-not-installed">{t("v2.greenlight.notInstalled")}</span>
      </Alert>
    );
  }
  if (gatewayId) return <GatewayScope gatewayId={gatewayId} project={project} />;
  if (status.refund_lab) {
    return <GreenlightScoped scope={status.refund_lab} request={{ kind: "refund_lab" }} project={project} />;
  }
  return (
    <Alert tone="info" action={<a className="v2-link" href="/v2/governance">{t("v2.greenlight.openGovernance")}</a>}>
      <span data-testid="greenlight-pick-gateway">{t("v2.greenlight.pickGateway")}</span>
    </Alert>
  );
}

function GatewayScope({ gatewayId, project }: { gatewayId: string; project: string | null }) {
  const { t } = useTranslation();
  const scope = useLoad(() => greenlightApi.gateway(gatewayId, project), `greenlight-gw:${project}:${gatewayId}`);
  if (scope.loading && !scope.data) return <Spin />;
  if (scope.error || !scope.data) {
    return (
      <Alert
        tone="warn"
        action={<a className="v2-link" href={`/v2/governance?view=gateway&gateway=${encodeURIComponent(gatewayId)}`}>
          {t("v2.greenlight.openGovernance")}
        </a>}
      >
        <span data-testid="greenlight-scope-error">{scope.error}</span>
      </Alert>
    );
  }
  return <GreenlightScoped scope={scope.data} request={{ kind: "gateway", gateway_id: gatewayId }} project={project} />;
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
  const [params, setParams] = useSearchParams();
  const conversationId = params.get("conversation");
  const [conversation, setConversation] = useState<GreenlightConversation | null>(null);
  const [rows, setRows] = useState<GreenlightLiveRow[]>([]);
  const [changes, setChanges] = useState<GreenlightChange[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [acting, setActing] = useState<{ id: string; kind: "confirm" | "reject" } | null>(null);
  const [cardError, setCardError] = useState<{ id: string; message: string } | null>(null);
  const abort = useRef<AbortController | null>(null);

  const load = useCallback(async (id: string) => {
    try {
      const conv = await greenlightApi.conversation(id, project);
      setConversation(conv);
      setRows(rowsFromTranscript(conv.transcript));
      setChanges(sortChanges(conv.pending_changes));
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    }
  }, [project]);

  useEffect(() => {
    if (conversationId) void load(conversationId);
    else {
      setConversation(null);
      setRows([]);
      setChanges([]);
    }
    return () => abort.current?.abort();
  }, [conversationId, load]);

  // a confirmed change runs on the backend: read it back until it settles
  const running = changes.filter(isRunning).map((c) => c.id).join(",");
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => {
      for (const id of running.split(",")) {
        greenlightApi.change(id, project)
          .then((c) => setChanges((list) => upsertChange(list, c)))
          .catch(() => undefined);
      }
    }, GREENLIGHT_CHANGE_POLL_MS);
    return () => window.clearInterval(timer);
  }, [running, project]);

  const start = async () => {
    try {
      const conv = await greenlightApi.createConversation(request, project);
      setParams((cur) => {
        const next = new URLSearchParams(cur);
        next.set("conversation", conv.id);
        return next;
      });
    } catch (err) {
      setError(errorMessage(err));
    }
  };

  const send = async () => {
    if (!conversation || !input.trim()) return;
    const text = input.trim();
    setInput("");
    setBusy(true);
    setError(null);
    setRows((cur) => [...cur, { role: "user", text }]);
    const controller = new AbortController();
    abort.current = controller;
    try {
      const res = await openGreenlightTurn(conversation.id, text, project, controller.signal);
      for await (const frame of sseEvents(res)) {
        const ev = frame as unknown as GreenlightTurnEvent;
        if (ev.event === "change") setChanges((list) => upsertChange(list, ev.data));
        setRows((cur) => applyTurnEvent(cur, ev));
      }
    } catch (err) {
      if (!controller.signal.aborted) setError(errorMessage(err));
    } finally {
      setBusy(false);
      setRows((cur) => applyTurnEvent(cur, { event: "done", data: { conversation_id: conversation.id } }));
    }
  };

  const decide = async (change: GreenlightChange, kind: "confirm" | "reject", code = "") => {
    setActing({ id: change.id, kind });
    setCardError(null);
    try {
      const next = kind === "confirm"
        ? await greenlightApi.confirm(change.id, code, project)
        : await greenlightApi.reject(change.id, project);
      setChanges((list) => upsertChange(list, next));
    } catch (err) {
      setCardError({ id: change.id, message: errorMessage(err) });
      greenlightApi.change(change.id, project)
        .then((c) => setChanges((list) => upsertChange(list, c)))
        .catch(() => undefined);
    } finally {
      setActing(null);
    }
  };

  return (
    <div className="v2-greenlight-grid">
      <div>
        <Card
          title={t("v2.greenlight.threadTitle")}
          end={
            <Button size="sm" disabled={!scope.preview.usable} onClick={start} testId="greenlight-new">
              {t("v2.greenlight.newConversation")}
            </Button>
          }
          testId="greenlight-thread-card"
        >
          {error && <div style={{ marginBottom: 12 }}><Alert tone="error">{error}</Alert></div>}
          {!conversationId ? (
            <div className="v2-muted" data-testid="greenlight-start">{t("v2.greenlight.startHint")}</div>
          ) : !conversation ? (
            <Spin />
          ) : (
            <GreenlightThread
              rows={rows}
              busy={busy}
              input={input}
              disabled={(conversation.busy && !busy) || !scope.preview.usable}
              onInput={setInput}
              onSend={() => void send()}
            />
          )}
        </Card>
      </div>
      <div>
        <Card title={t("v2.greenlight.changesTitle")} sub={t("v2.greenlight.changesSub")} testId="greenlight-changes">
          <GreenlightChanges
            changes={changes}
            acting={acting}
            cardError={cardError}
            onConfirm={(c, code) => void decide(c, "confirm", code)}
            onReject={(c) => void decide(c, "reject")}
          />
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
  onConfirm,
  onReject,
}: {
  changes: GreenlightChange[];
  acting: { id: string; kind: "confirm" | "reject" } | null;
  cardError: { id: string; message: string } | null;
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
          onConfirm={(code) => onConfirm(c, code)}
          onReject={() => onReject(c)}
        />
      ))}
    </div>
  );
}
