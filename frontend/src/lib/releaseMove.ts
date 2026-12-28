/**
 * Moving an agent's `live` endpoint (sign off, roll back, the first move to `live`) takes
 * seconds on platform V1 and minutes on V2, and the request waits for it. A proxy in front
 * of the console can give up first (a reference CloudFront distribution after 60 seconds)
 * while the backend goes on. So a lost answer says nothing about the move: the page asks
 * the backend how it ends (`operation` of `GET /api/agents/{id}/release`).
 */
import { useEffect, useRef } from "react";

import { ApiError, dlcApi, messageWithRaw } from "./api";

/** The running or last move of `live`; `error` is what the lost request would have answered. */
export interface ReleaseMove {
  action: "sign" | "rollback" | "migrate";
  version: string | null;
  status: "running" | "succeeded" | "failed";
  request_id: string | null;
  started_at: string | null;
  finished_at: string | null;
  error: { code: string; message: string } | null;
}

export const MOVE_POLL_MS = 5_000;
/** longer than the backend waits for AWS at most (10.5 minutes) */
const MOVE_GIVE_UP_MS = 15 * 60_000;

const NO_ANSWER = new Set(["http.408", "http.502", "http.503", "http.504", "http.524", "http.invalid_json"]);

/** Whether the request failed on its way, not in the backend (which answers with its own code). */
export function answerLost(err: unknown): boolean {
  return err instanceof TypeError || (err instanceof ApiError && NO_ANSWER.has(err.code));
}

export function moveError(move: ReleaseMove): ApiError {
  const { code, message } = move.error ?? { code: "release.endpoint_failed", message: "" };
  return new ApiError(code, messageWithRaw(code, message), null, { rawMessage: message });
}

const wait = (ms: number) => new Promise<void>((done) => setTimeout(done, ms));

/**
 * Sends a move and resolves when it is done, or rejects with why it is not, also when the
 * answer to the request itself is lost. The original error stands when the backend knows
 * nothing of the request: it never arrived, or the backend was restarted.
 */
export async function settleMove(agentId: string, send: (requestId: string) => Promise<unknown>): Promise<void> {
  const requestId = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
  try {
    await send(requestId);
  } catch (err) {
    if (!answerLost(err)) throw err;
    const until = Date.now() + MOVE_GIVE_UP_MS;
    while (Date.now() < until) {
      let move: ReleaseMove | null | undefined;
      try {
        move = (await dlcApi.release(agentId)).operation;
      } catch (again) {
        if (!answerLost(again)) throw again;
        await wait(MOVE_POLL_MS);
        continue;
      }
      if (move?.request_id !== requestId) throw err;
      if (move.status === "succeeded") return;
      if (move.status === "failed") throw moveError(move);
      await wait(MOVE_POLL_MS);
    }
    throw err;
  }
}

/** Re-reads the page while a move runs that this page did not start, or no longer waits for. */
export function useMoveWatch(move: ReleaseMove | null | undefined, reload: () => void): void {
  const latest = useRef(reload);
  latest.current = reload;
  const running = move?.status === "running";
  useEffect(() => {
    if (!running) return;
    const id = window.setInterval(() => latest.current(), MOVE_POLL_MS);
    return () => window.clearInterval(id);
  }, [running]);
}
