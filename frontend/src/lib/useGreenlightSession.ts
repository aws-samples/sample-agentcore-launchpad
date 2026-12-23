/**
 * One Greenlight conversation's live state, shared by the V2 and V3 pages: the
 * transcript a turn's SSE events build, the change list (a confirmed change is read
 * back until it settles), and the start / send / confirm / reject actions. The
 * conversation id lives in the page URL (`?conversation=`), so a reload reopens it.
 *
 * Around it, the gateway's history: every conversation on the scope (who started it,
 * its derived status), and its "all changes" list. With no `?conversation=` in the URL
 * the page reopens the caller's own unfinished conversation active in the last 24 hours
 * (the server names it, `history.resume`) — once, when the page opens; otherwise it
 * starts fresh and "New chat" is always there.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { ApiError, errorMessage } from "./api";
import {
  greenlightApi,
  openGreenlightTurn,
  type GreenlightChange,
  type GreenlightConversation,
  type GreenlightHistory,
  type GreenlightScopeChange,
  type GreenlightScopeRequest,
} from "./api/greenlight";
import { sseEvents } from "./assistant";
import {
  applyTurnEvent,
  GREENLIGHT_CHANGE_POLL_MS,
  isRunning,
  reopenTarget,
  rowsFromTranscript,
  sortChanges,
  upsertChange,
  type GreenlightLiveRow,
  type GreenlightTurnEvent,
} from "./greenlight";

/** The backend's code for a conversation that is missing or not visible (404). */
const GREENLIGHT_CONVERSATION_MISSING = "greenlight conversation";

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
  // the last delete that was refused, also in `error`; until a conversation is read again
  const [removeError, setRemoveError] = useState<string | null>(null);
  // the conversation the URL names that does not exist or is not readable here
  const [missingId, setMissingId] = useState<string | null>(null);
  const [acting, setActing] = useState<GreenlightAction | null>(null);
  const [cardError, setCardError] = useState<{ id: string; message: string } | null>(null);
  const abort = useRef<AbortController | null>(null);
  const [history, setHistory] = useState<GreenlightHistory | null>(null);
  const [allChanges, setAllChanges] = useState<GreenlightScopeChange[] | null>(null);
  const resolved = useRef(false);
  const scopeKey = request.kind === "gateway" ? `gateway:${request.gateway_id}` : "refund_lab";

  const load = useCallback(async (id: string) => {
    setRemoveError(null);
    try {
      const conv = await greenlightApi.conversation(id, project);
      setConversation(conv);
      setRows(rowsFromTranscript(conv.transcript));
      setChanges(sortChanges(conv.pending_changes));
      setError(null);
      setMissingId(null);
    } catch (err) {
      if (err instanceof ApiError && err.code === GREENLIGHT_CONVERSATION_MISSING) setMissingId(id);
      setError(errorMessage(err));
    }
  }, [project]);

  const loadHistory = useCallback(async () => {
    try {
      const next = await greenlightApi.history(request, project);
      setHistory(next);
      return next;
    } catch (err) {
      setError(errorMessage(err));
      return null;
    }
    // the scope, not the request object, is what a reload depends on
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeKey, project]);

  const loadAllChanges = useCallback(async () => {
    try {
      setAllChanges(await greenlightApi.scopeChanges(request, project));
    } catch (err) {
      setError(errorMessage(err));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeKey, project]);

  // the conversation's own head (status, read-only) after something changed it, without
  // touching the rows a turn is streaming
  const refreshMeta = useCallback(async (id: string) => {
    try {
      const conv = await greenlightApi.conversation(id, project);
      setConversation((cur) => (cur && cur.id === id ? { ...cur, ...conv, transcript: cur.transcript } : cur));
    } catch {
      /* the next load shows it */
    }
  }, [project]);

  // the history of this scope, and the one-time reopen of the caller's unfinished chat
  useEffect(() => {
    resolved.current = false;
    setHistory(null);
    setAllChanges(null);
    let live = true;
    void loadHistory().then((h) => {
      if (!live || !h) return;
      const target = reopenTarget(params.get("conversation"), h.resume, resolved.current);
      resolved.current = true;
      if (target) {
        setParams((cur) => {
          const next = new URLSearchParams(cur);
          next.set("conversation", target);
          return next;
        }, { replace: true });
      }
    });
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeKey, project]);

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

  // a settled change can complete the conversation (its run closed): read its head again
  const wasRunning = useRef(false);
  useEffect(() => {
    if (running) {
      wasRunning.current = true;
      return;
    }
    if (!wasRunning.current || !conversationId) return;
    wasRunning.current = false;
    void refreshMeta(conversationId);
    void loadHistory();
    if (allChanges !== null) void loadAllChanges();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running]);

  const select = (id: string) => {
    resolved.current = true;
    setParams((cur) => {
      const next = new URLSearchParams(cur);
      next.set("conversation", id);
      return next;
    });
  };

  const start = async () => {
    resolved.current = true;
    try {
      const conv = await greenlightApi.createConversation(request, project);
      setParams((cur) => {
        const next = new URLSearchParams(cur);
        next.set("conversation", conv.id);
        return next;
      });
      void loadHistory();
    } catch (err) {
      setError(errorMessage(err));
    }
  };

  /** Delete one of the caller's own conversations (and its Memory events). */
  const remove = async (id: string) => {
    setRemoveError(null);
    try {
      await greenlightApi.deleteConversation(id, project);
      if (id === conversationId) {
        setParams((cur) => {
          const next = new URLSearchParams(cur);
          next.delete("conversation");
          return next;
        });
      }
      void loadHistory();
      if (allChanges !== null) void loadAllChanges();
    } catch (err) {
      setError(errorMessage(err));
      setRemoveError(errorMessage(err));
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
      void refreshMeta(conversation.id);
      void loadHistory();
      if (allChanges !== null) void loadAllChanges();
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
      void loadHistory();
      if (allChanges !== null) void loadAllChanges();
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
    conversationId, conversation, rows, changes, input, setInput, busy, error, removeError, missingId, acting, cardError,
    start, send, decide,
    history, allChanges, loadAllChanges, select, remove,
  };
}
