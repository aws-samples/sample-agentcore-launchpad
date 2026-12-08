// Loads what each listed session said — its first user input and last agent reply —
// from `/api/observability/session-previews`, for the cells in `SessionContent.tsx`.
import { useEffect, useRef, useState } from "react";

import { api, type ObsSessionPreview, type ObsSessionRow } from "../lib/api";

/** the backend's per-call cap (`observability.MAX_PREVIEW_SESSIONS`) */
const PREVIEW_BATCH = 20;

/** Previews of `rows`, loaded for the rows that have none yet (in batches of
 *  {@link PREVIEW_BATCH}) and kept until `reset`; a failed call marks its rows
 *  `read_failed` rather than leaving them loading. */
export function useSessionPreviews(rows: ObsSessionRow[], agentId: string | null | undefined) {
  const [previews, setPreviews] = useState<Record<string, ObsSessionPreview>>({});
  const pending = useRef(new Set<string>());

  useEffect(() => {
    if (!agentId) return;
    const want = rows.filter((s) => !previews[s.session_id] && !pending.current.has(s.session_id));
    if (want.length === 0) return;
    want.forEach((s) => pending.current.add(s.session_id));
    const merge = (got: ObsSessionPreview[]) =>
      setPreviews((prev) => ({ ...prev, ...Object.fromEntries(got.map((p) => [p.session_id, p])) }));
    for (let i = 0; i < want.length; i += PREVIEW_BATCH) {
      const batch = want.slice(i, i + PREVIEW_BATCH);
      api
        .obsSessionPreviews(
          batch.map((s) => ({ session_id: s.session_id, first: s.first ?? null })),
          agentId,
        )
        .then((res) => {
          // a row the answer leaves out must not be asked for again on every render
          const got = new Set(res.previews.map((p) => p.session_id));
          const missing = batch
            .filter((s) => !got.has(s.session_id))
            .map((s) => ({ session_id: s.session_id, available: false, reason: "not_found", input: null, output: null, user_turns: 0 }));
          merge([...res.previews, ...missing]);
        })
        .catch(() =>
          merge(
            batch.map((s) => ({ session_id: s.session_id, available: false, reason: "read_failed", input: null, output: null, user_turns: 0 })),
          ),
        )
        .finally(() => batch.forEach((s) => pending.current.delete(s.session_id)));
    }
  }, [rows, previews, agentId]);

  return { previews, reset: () => setPreviews({}) };
}
