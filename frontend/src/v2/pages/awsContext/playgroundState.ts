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
  priorTurns: number;
  truncated?: boolean;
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

export const newTurn = (id: number, question: string, priorTurns = 0): PlaygroundTurn => ({
  id, question, priorTurns, phase: "streaming", steps: [], text: "", result: null, error: null,
});

const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** Fold one SSE event into a turn. A finished turn ignores anything after it. */
export function applyEvent(turn: PlaygroundTurn, event: string, data: unknown): PlaygroundTurn {
  if (turn.phase !== "streaming" || !isRecord(data)) return turn;
  switch (event) {
    case "step":
      return turn.steps.length >= MAX_STEPS
        ? { ...turn, truncated: true }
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

/** The retrieved sources the answer's citations point at, in AWS rank order; the
 *  rest of the ranked context follows (`cited` false). */
export function rankedSources(result: AgentContextDoneEvent): { source: AgentContextSource; cited: boolean }[] {
  const cited = new Set(result.citations.flatMap((c) => c.references.map(sourceKey)));
  const first = result.sources.filter((s) => cited.has(sourceKey(s)));
  const rest = result.sources.filter((s) => !cited.has(sourceKey(s)));
  return [...first.map((source) => ({ source, cited: true })), ...rest.map((source) => ({ source, cited: false }))];
}

/** A cited document that the ranked context did not include (only its id is known). */
export function uncitedReferences(result: AgentContextDoneEvent): string[] {
  const known = new Set(result.sources.map(sourceKey));
  const out: string[] = [];
  for (const ref of result.citations.flatMap((c) => c.references)) {
    if (!known.has(sourceKey(ref)) && !out.includes(ref.id)) out.push(ref.id);
  }
  return out;
}

/** A playground conversation id (groups the turns in AWS Context's traces), from the
 *  platform's CSPRNG — unguessable, so one member's traces never collide with another's. */
export function newSessionId(uuid: () => string = () => crypto.randomUUID()): string {
  return `lp-${uuid().replace(/-/g, "")}`;
}

export const sourceKey = (source: { kind: string; id: string }) => JSON.stringify([source.kind, source.id]);

/** AWS offsets refer to Unicode characters in the original answer, end exclusive. */
export function passage(answer: string, start: number | null, end: number | null) {
  const chars = Array.from(answer);
  if (start == null || end == null || !Number.isInteger(start) || !Number.isInteger(end)
    || start < 0 || end <= start || end > chars.length) return "";
  return chars.slice(start, end).join("").trim();
}

/** AWS ids may contain a nested, percent-encoded table ARN. Keep the raw id for joins. */
export function shortId(id: string): string {
  let decoded = id;
  for (let i = 0; i < 2; i++) {
    try { decoded = decodeURIComponent(decoded); } catch { break; }
  }
  return decoded.split(" → ").map((part) => part.split(/[/#]/).pop() || part).join(" → ");
}

/** Local scenario files are untrusted. Keep only questions, never expected answers. */
export function scenarioQuestions(value: unknown): string[] {
  if (!isRecord(value) || !Array.isArray(value.scenarios)) return [];
  return value.scenarios.flatMap((s) => {
    const query = isRecord(s) && typeof s.query === "string" ? s.query.trim() : "";
    return query && query.length <= 4000 ? [query] : [];
  }).slice(0, 200);
}
