import { type ComponentType, createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";

import { errorMessage } from "../lib/api";
import { type EvaluationRunInfo, failureReasonPending } from "../lib/evaluation";
import { loadScope, saveScope, type ScopeDismissals, withDismissal, withoutDismissal } from "./attentionDismiss";

export type ToastFn = (tone: "success" | "error", text: string) => void;

export const ToastContext = createContext<ToastFn>(() => undefined);

/**
 * Shell-provided control rendered at the end of every PageHeader (the module's
 * demo-video button). Null outside the V2 shell, so a page renders without it.
 */
export const PageHeaderAsideContext = createContext<ComponentType | null>(null);

/** Transient success/error message at the top of the V2 shell. */
export function useV2Toast(): ToastFn {
  return useContext(ToastContext);
}

/** Client-side paging over an in-memory list (the backend lists are bounded). */
export function usePaged<T>(rows: T[], pageSize = 10) {
  const [page, setPage] = useState(1);
  const pages = Math.max(1, Math.ceil(rows.length / pageSize));
  const safe = Math.min(page, pages);
  const slice = useMemo(
    () => rows.slice((safe - 1) * pageSize, safe * pageSize),
    [rows, safe, pageSize],
  );
  return { page: safe, pages, setPage, slice, total: rows.length };
}

export interface Loaded<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => void;
}

/**
 * Fetch on mount and whenever `key` changes; `reload()` refetches. A response
 * that arrives after a newer request started is dropped, so a slow first load
 * can never overwrite a fresher one.
 */
export function useLoad<T>(fetcher: () => Promise<T>, key: string): Loaded<T> {
  const [state, setState] = useState<{ data: T | null; error: string | null; loading: boolean }>({
    data: null,
    error: null,
    loading: true,
  });
  const [nonce, setNonce] = useState(0);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  useEffect(() => {
    let live = true;
    setState((prev) => ({ ...prev, loading: true, error: null }));
    fetcherRef
      .current()
      .then((data) => {
        if (live) setState({ data, error: null, loading: false });
      })
      .catch((err: unknown) => {
        if (live) setState((prev) => ({ ...prev, error: errorMessage(err), loading: false }));
      });
    return () => {
      live = false;
    };
  }, [key, nonce]);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  return { ...state, reload };
}

/**
 * Reading a run's results fills in, server side, why its sessions have no score when the
 * row does not say yet: re-read the row then. Once per run, given a `reload` that is
 * stable and keeps the row on the page while it reads.
 */
export function useReasonFilledIn(run: EvaluationRunInfo | undefined | null, resultsRead: boolean, reload: () => void): void {
  const id = run && resultsRead && failureReasonPending(run) ? run.id : null;
  useEffect(() => {
    if (id) reload();
  }, [id, reload]);
}

export interface AttentionDismissals {
  /** the `dismissKey`s dismissed in this scope */
  dismissed: ReadonlySet<string>;
  dismiss: (key: string) => void;
  restore: (key: string) => void;
}

/**
 * An attention panel's per-browser dismissals (`attentionDismiss.ts`). The scope's entries
 * are read once and kept in React state; each change is written through to localStorage.
 * Without a scope nothing is dismissed and both calls do nothing. When storage is
 * unavailable a dismissal still holds until the panel unmounts (a reload, or leaving the
 * page).
 */
export function useAttentionDismissals(scope: string | undefined): AttentionDismissals {
  const [state, setState] = useState<{ scope: string | undefined; entries: ScopeDismissals }>(() => ({
    scope,
    entries: scope ? loadScope(scope) : {},
  }));
  let current = state;
  if (state.scope !== scope) {
    // a panel whose scope changes re-reads (state adjusted during render, not in an effect)
    current = { scope, entries: scope ? loadScope(scope) : {} };
    setState(current);
  }
  const { entries } = current;
  const dismissed = useMemo(() => new Set(Object.keys(entries)), [entries]);
  const update = useCallback(
    (next: ScopeDismissals) => {
      if (!scope) return;
      setState({ scope, entries: next });
      saveScope(scope, next);
    },
    [scope],
  );
  const dismiss = useCallback((key: string) => update(withDismissal(entries, key)), [update, entries]);
  const restore = useCallback((key: string) => update(withoutDismissal(entries, key)), [update, entries]);
  return { dismissed, dismiss, restore };
}
