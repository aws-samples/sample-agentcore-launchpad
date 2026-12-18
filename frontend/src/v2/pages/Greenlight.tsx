import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useSearchParams } from "react-router-dom";

import { errorMessage } from "../../lib/api";
import {
  greenlightApi,
  openGreenlightTurn,
  type GreenlightChange,
  type GreenlightConversation,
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
 * Greenlight 助手 — the refund lab learner's page (project-scoped, `/v2/greenlight`).
 * The learner talks to the `greenlight-steward` preset; every change it proposes shows
 * here with its exact command, the model's explanation and a one-time code, and runs
 * only when the learner confirms it. `?conversation=<id>` reopens a conversation.
 */
export function V2Greenlight() {
  const { t } = useTranslation();
  const { current } = useProject();
  const project = current?.id ?? null;
  const status = useLoad(() => greenlightApi.status(project), `greenlight:${project}`);
  return (
    <div data-testid="v2-greenlight">
      <PageHeader title={t("v2.greenlight.title")} desc={t("v2.greenlight.desc")} />
      {status.loading && !status.data ? (
        <Spin />
      ) : status.error ? (
        <Alert tone="error" action={<Button size="sm" onClick={status.reload}>{t("v2.common.retry")}</Button>}>
          {status.error}
        </Alert>
      ) : status.data ? (
        <GreenlightGate status={status.data} project={project} />
      ) : null}
    </div>
  );
}

/** What the page shows before a conversation can start. */
export function GreenlightGate({ status, project }: { status: GreenlightStatus; project: string | null }) {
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
  return <GreenlightWorkspace status={status} project={project} />;
}

export function GreenlightFactsCard({ status }: { status: Extract<GreenlightStatus, { enabled: true }> }) {
  const { t } = useTranslation();
  const f = status.facts;
  return (
    <Card title={t("v2.greenlight.factsTitle")} sub={t("v2.greenlight.factsSub")} testId="greenlight-facts">
      <Descriptions
        one
        items={[
          { label: t("v2.greenlight.facts.model"), value: <span className="mono">{status.model_id}</span> },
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
  status,
  project,
}: {
  status: Extract<GreenlightStatus, { enabled: true }>;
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
      const conv = await greenlightApi.createConversation(project);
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
          end={<Button size="sm" onClick={start} testId="greenlight-new">{t("v2.greenlight.newConversation")}</Button>}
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
              disabled={conversation.busy && !busy}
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
        <GreenlightFactsCard status={status} />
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
