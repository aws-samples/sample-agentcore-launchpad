import type {
  AgentContextDoneEvent,
  AgentContextErrorEvent,
  AgentContextSource,
  AgentContextStepEvent,
  AgentContextTurn,
} from "../../../lib/api/awsContext";

/**
 * The AWS Context playground's turn model: one question to an Agent Context and what
 * streamed back (`step | token | done | error`, normalized by the backend). Pure, so
 * the event handling is unit-testable without a DOM.
 */

export type TurnPhase = "streaming" | "done" | "error" | "stopped";

export interface PlaygroundTurn {
  id: number;
  question: string;
  phase: TurnPhase;
  steps: AgentContextStepEvent[];
  /** answer text as AWS Context streamed it */
  text: string;
  result: AgentContextDoneEvent | null;
  error: AgentContextErrorEvent | null;
}

/** A turn keeps at most this many trace steps (a long retrieval loop emits many). */
export const MAX_STEPS = 100;
/** Earlier turns sent as conversation history (AWS allows 100 messages). */
export const MAX_HISTORY_TURNS = 10;

export const newTurn = (id: number, question: string): PlaygroundTurn => ({
  id, question, phase: "streaming", steps: [], text: "", result: null, error: null,
});

const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** Fold one SSE event into a turn. A finished turn ignores anything after it. */
export function applyEvent(turn: PlaygroundTurn, event: string, data: unknown): PlaygroundTurn {
  if (turn.phase !== "streaming" || !isRecord(data)) return turn;
  switch (event) {
    case "step":
      return turn.steps.length >= MAX_STEPS
        ? turn
        : { ...turn, steps: [...turn.steps, data as unknown as AgentContextStepEvent] };
    case "token":
      return typeof data.text === "string" ? { ...turn, text: turn.text + data.text } : turn;
    case "done":
      return { ...turn, phase: "done", result: data as unknown as AgentContextDoneEvent };
    case "error":
      return { ...turn, phase: "error", error: data as unknown as AgentContextErrorEvent };
    default:
      return turn;
  }
}

/** The stream ended. Aborted by the member ⇒ `stopped`; otherwise a stream that
 *  never said `done` or `error` was cut off (the network dropped it). */
export function finishTurn(turn: PlaygroundTurn, aborted: boolean): PlaygroundTurn {
  if (turn.phase !== "streaming") return turn;
  if (aborted) return { ...turn, phase: "stopped" };
  return failTurn(turn, "aws_context.incomplete", "");
}

/** The request itself failed (an `ApiError` before the stream, or the network). */
export function failTurn(turn: PlaygroundTurn, code: string, message: string): PlaygroundTurn {
  if (turn.phase !== "streaming") return turn;
  return { ...turn, phase: "error", error: { code, message } };
}

/** What the answer bubble shows: the final answer, else the streamed text. */
export const answerOf = (turn: PlaygroundTurn): string => turn.result?.answer || turn.text;

/** The conversation so far, as AgenticRetrieveStream messages: answered turns only,
 *  the newest `MAX_HISTORY_TURNS` of them. */
export function historyOf(turns: PlaygroundTurn[]): AgentContextTurn[] {
  return turns
    .filter((turn) => turn.phase === "done" && answerOf(turn).trim())
    .slice(-MAX_HISTORY_TURNS)
    .flatMap((turn): AgentContextTurn[] => [
      { role: "user", content: turn.question },
      { role: "assistant", content: answerOf(turn) },
    ]);
}

/** The retrieved sources the answer's citations point at, in citation order; the
 *  rest of the ranked context follows (`cited` false). */
export function rankedSources(result: AgentContextDoneEvent): { source: AgentContextSource; cited: boolean }[] {
  const cited = new Set(result.citations.flatMap((c) => c.references.map((r) => r.id)));
  const first = result.sources.filter((s) => cited.has(s.id));
  const rest = result.sources.filter((s) => !cited.has(s.id));
  return [...first.map((source) => ({ source, cited: true })), ...rest.map((source) => ({ source, cited: false }))];
}

/** A cited document that the ranked context did not include (only its id is known). */
export function uncitedReferences(result: AgentContextDoneEvent): string[] {
  const known = new Set(result.sources.map((s) => s.id));
  const out: string[] = [];
  for (const ref of result.citations.flatMap((c) => c.references)) {
    if (!known.has(ref.id) && !out.includes(ref.id)) out.push(ref.id);
  }
  return out;
}

/** A playground conversation id (groups the turns in AWS Context's traces), from the
 *  platform's CSPRNG — unguessable, so one member's traces never collide with another's. */
export function newSessionId(uuid: () => string = () => crypto.randomUUID()): string {
  return `lp-${uuid().replace(/-/g, "")}`;
}
