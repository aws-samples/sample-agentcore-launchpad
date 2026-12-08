// Loads what each listed session said — its first user input and last agent reply —
// from `/api/observability/session-previews`, for the cells in `SessionContent.tsx`.
import { useEffect, useMemo, useRef, useState } from "react";

import { api, type ObsSessionPreview, type ObsSessionRow } from "../lib/api";

/** the backend's per-call cap (`observability.MAX_PREVIEW_SESSIONS`) */
const PREVIEW_BATCH = 20;

/** The platform agent a row's content is read for: one id for every row, or per row
 *  (a table listing several agents' sessions). */
export type PreviewAgent = string | null | undefined | ((row: ObsSessionRow) => string | null | undefined);

const unavailable = (sessionId: string, reason: string): ObsSessionPreview => ({
  session_id: sessionId,
  available: false,
  reason,
  input: null,
  output: null,
  user_turns: 0,
});

/** Previews of `rows` by session id, loaded for the rows that have none yet (one call
 *  per agent and {@link PREVIEW_BATCH} sessions) and kept until `reset`; a failed
 *  call marks its rows `read_failed` rather than leaving them loading.
 *
 *  The agent attributes a session no ledger row claims (its content is read from
 *  that agent's memory); without one only chat / evaluation sessions resolve. A
 *  preview is cached per (agent, session), so changing the agent re-reads. */
export function useSessionPreviews(rows: ObsSessionRow[], agent: PreviewAgent) {
  const [loaded, setLoaded] = useState<Record<string, ObsSessionPreview>>({});
  const pending = useRef(new Set<string>());
  const agentOf = useMemo(() => (typeof agent === "function" ? agent : () => agent), [agent]);
  const keyOf = (row: ObsSessionRow) => `${agentOf(row) ?? ""}\u0000${row.session_id}`;

  useEffect(() => {
    const byAgent = new Map<string, ObsSessionRow[]>();
    for (const row of rows) {
      const key = `${agentOf(row) ?? ""}\u0000${row.session_id}`;
      if (loaded[key] || pending.current.has(key)) continue;
      pending.current.add(key);
      const id = agentOf(row) ?? "";
      byAgent.set(id, [...(byAgent.get(id) ?? []), row]);
    }
    for (const [id, want] of byAgent) {
      const merge = (got: ObsSessionPreview[]) =>
        setLoaded((prev) => ({ ...prev, ...Object.fromEntries(got.map((p) => [`${id}\u0000${p.session_id}`, p])) }));
      for (let i = 0; i < want.length; i += PREVIEW_BATCH) {
        const batch = want.slice(i, i + PREVIEW_BATCH);
        api
          .obsSessionPreviews(
            batch.map((s) => ({ session_id: s.session_id, first: s.first ?? null })),
            id || null,
          )
          .then((res) => {
            // a row the answer leaves out must not be asked for again on every render
            const got = new Set(res.previews.map((p) => p.session_id));
            merge([...res.previews, ...batch.filter((s) => !got.has(s.session_id)).map((s) => unavailable(s.session_id, "not_found"))]);
          })
          .catch(() => merge(batch.map((s) => unavailable(s.session_id, "read_failed"))))
          .finally(() => batch.forEach((s) => pending.current.delete(`${id}\u0000${s.session_id}`)));
      }
    }
  }, [rows, loaded, agentOf]);

  const previews: Record<string, ObsSessionPreview> = {};
  for (const row of rows) {
    const hit = loaded[keyOf(row)];
    if (hit) previews[row.session_id] = hit;
  }
  return { previews, reset: () => setLoaded({}) };
}
