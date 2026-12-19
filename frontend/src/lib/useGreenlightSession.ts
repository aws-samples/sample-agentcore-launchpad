/**
 * One Greenlight conversation's live state, shared by the V2 and V3 pages: the
 * transcript a turn's SSE events build, the change list (a confirmed change is read
 * back until it settles), and the start / send / confirm / reject actions. The
 * conversation id lives in the page URL (`?conversation=`), so a reload reopens it.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { errorMessage } from "./api";
import {
  greenlightApi,
  openGreenlightTurn,
  type GreenlightChange,
  type GreenlightConversation,
  type GreenlightScopeRequest,
} from "./api/greenlight";
import { sseEvents } from "./assistant";
import {
  applyTurnEvent,
  GREENLIGHT_CHANGE_POLL_MS,
  isRunning,
  rowsFromTranscript,
  sortChanges,
  upsertChange,
  type GreenlightLiveRow,
  type GreenlightTurnEvent,
} from "./greenlight";

export type GreenlightAction = { id: string; kind: "confirm" | "reject" };

export function useGreenlightSession(request: GreenlightScopeRequest, project: string | null) {
  const [params, setParams] = useSearchParams();
  const conversationId = params.get("conversation");
  const [conversation, setConversation] = useState<GreenlightConversation | null>(null);
  const [rows, setRows] = useState<GreenlightLiveRow[]>([]);
  const [changes, setChanges] = useState<GreenlightChange[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [acting, setActing] = useState<GreenlightAction | null>(null);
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

  return {
    conversationId, conversation, rows, changes, input, setInput, busy, error, acting, cardError,
    start, send, decide,
  };
}
