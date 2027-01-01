// Every status the console shows is mapped onto a Signal exactly once, here — so
// mint always means "running as intended", amber "waiting on someone", coral "it
// needs you", wherever it appears. Pure functions, unit-tested.
import type { AgentInfo, AssistantConversationSummary, AssistantProposalStatus } from "../lib/api";
import type { GateVerdict, ReleaseRecord } from "../lib/dlc";
import { resourceState } from "../lib/knowledgeBases";
import type { Signal } from "./ui";

export function agentSignal(agent: Pick<AgentInfo, "status">): Signal {
  switch (agent.status) {
    case "active":
      return "ok";
    case "deploying":
      return "wait";
    case "failed":
      return "act";
    default:
      return "off";
  }
}

export function gateSignal(verdict: GateVerdict | null | undefined): Signal {
  if (verdict === "PASS") return "ok";
  if (verdict === "BLOCKED") return "act";
  // INVALID is not a failure but it does need someone to fix the evidence
  if (verdict === "INVALID") return "wait";
  return "off";
}

export function releaseSignal(decision: ReleaseRecord["decision"] | null | undefined): Signal {
  switch (decision) {
    case "released":
      return "ok";
    case "pending":
    case "open":
      return "wait";
    case "blocked":
    case "invalid":
      return "act";
    default:
      return "off";
  }
}

/** What an agent has waiting: what happened and how urgent. The Command center ranks it
 *  among everything else it reads (`pages/home/todo.ts`). */
export interface Attention {
  key: string;
  signal: Signal;
  agentId: string;
  agentName: string;
  kind: "deploy_failed" | "release_waiting" | "gate_invalid" | "gate_blocked" | "deploying";
  at: string | null;
}

export function attentionFor(
  agent: Pick<AgentInfo, "id" | "name" | "display_name" | "status" | "updated_at">,
  pending: Pick<ReleaseRecord, "decision" | "gate_report" | "created_at"> | null,
): Attention[] {
  const name = agent.display_name || agent.name;
  const base = { agentId: agent.id, agentName: name };
  const out: Attention[] = [];
  if (agent.status === "failed") {
    out.push({ ...base, key: `${agent.id}:failed`, signal: "act", kind: "deploy_failed", at: agent.updated_at });
  } else if (agent.status === "deploying") {
    out.push({ ...base, key: `${agent.id}:deploying`, signal: "wait", kind: "deploying", at: agent.updated_at });
  }
  if (pending) {
    const verdict = (pending.gate_report as { verdict?: GateVerdict } | undefined)?.verdict;
    if (verdict === "BLOCKED") {
      out.push({ ...base, key: `${agent.id}:blocked`, signal: "act", kind: "gate_blocked", at: pending.created_at });
    } else if (verdict === "INVALID") {
      out.push({ ...base, key: `${agent.id}:invalid`, signal: "wait", kind: "gate_invalid", at: pending.created_at });
    } else if (pending.decision === "pending" || pending.decision === "open") {
      out.push({ ...base, key: `${agent.id}:waiting`, signal: "wait", kind: "release_waiting", at: pending.created_at });
    }
  }
  return out;
}

/** A registry record: approved is in service; pending waits on a reviewer. */
export function registrySignal(status: string): Signal {
  if (status === "APPROVED") return "ok";
  if (status === "PENDING_APPROVAL") return "wait";
  if (status === "REJECTED") return "act";
  return "off";
}

/** A knowledge base: ACTIVE serves retrieval; creating / deleting / updating move on their own. */
export function kbSignal(status: string): Signal {
  const s = String(status).toUpperCase();
  if (s === "ACTIVE") return "ok";
  if (s === "FAILED") return "act";
  if (s === "CREATING" || s === "DELETING" || s === "UPDATING") return "wait";
  return "off";
}

/** A data source, ingestion job or document status (raw AWS enums). */
export function resourceSignal(status: string): Signal {
  const state = resourceState(status);
  return state === "good" ? "ok" : state === "crit" ? "act" : state === "warn" ? "wait" : "off";
}

/** Where a conversation is: still talking, a proposal to review, approved, or set aside. */
export function conversationSignal(c: Pick<AssistantConversationSummary, "proposal_status" | "turn_in_progress">): Signal {
  if (c.turn_in_progress !== null) return "info";
  const status: AssistantProposalStatus | null = c.proposal_status;
  if (status === "approved") return "ok";
  if (status === "draft") return "wait";
  if (status === "invalid") return "act";
  if (status === "rejected" || status === "superseded") return "off";
  return "info";
}
