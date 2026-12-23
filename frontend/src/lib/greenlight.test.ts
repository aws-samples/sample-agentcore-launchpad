import { describe, expect, it } from "vitest";

import type { GreenlightChange } from "./api/greenlight";
import {
  applyTurnEvent,
  canDecide,
  canDelete,
  changeTone,
  codeMatches,
  formatStarted,
  hasOutcome,
  isPending,
  planHead,
  planLines,
  readerKey,
  readOnlyKey,
  reopenTarget,
  resetNotes,
  resultText,
  rowsFromTranscript,
  sortChanges,
  startedOver,
  statusKey,
  statusTone,
  upsertChange,
  VIEWER_TEXT,
} from "./greenlight";

const change = (over: Partial<GreenlightChange>): GreenlightChange => ({
  id: "c1", conversation_id: "v1", kind: "approve", label: "Approve",
  command: "sh scripts/run project.approval approve --answer a1", summary: "save v1",
  status: "pending", code: "ABC234", decided_by: null, decided_at: null,
  created_at: "2026-12-18T10:00:00+00:00", expires_at: null, exit_code: null, result: null,
  ...over,
});

describe("greenlight transcript", () => {
  it("streams deltas into one assistant row and closes it on a tool call and on done", () => {
    let rows = rowsFromTranscript([{ role: "user", text: "规则", at: "" }]);
    rows = applyTurnEvent(rows, { event: "delta", data: { text: "好" } });
    rows = applyTurnEvent(rows, { event: "delta", data: { text: "的" } });
    expect(rows[1]).toEqual({ role: "assistant", text: "好的", streaming: true });
    rows = applyTurnEvent(rows, { event: "tool_call", data: { name: "greenlight_run" } });
    expect(rows[1].streaming).toBe(false);
    expect(rows[2]).toEqual({ role: "tool", text: "greenlight_run" });
    rows = applyTurnEvent(rows, { event: "delta", data: { text: "完成" } });
    rows = applyTurnEvent(rows, { event: "done", data: { conversation_id: "v1" } });
    expect(rows.map((r) => r.role)).toEqual(["user", "assistant", "tool", "assistant"]);
    expect(rows.every((r) => !r.streaming)).toBe(true);
  });

  it("shows a turn error as its own row and ignores heartbeats", () => {
    const rows = applyTurnEvent(
      applyTurnEvent([], { event: "heartbeat", data: {} }),
      { event: "error", data: { code: "greenlight_steward.busy", message: "busy" } },
    );
    expect(rows).toEqual([{ role: "error", text: "busy" }]);
  });
});

describe("greenlight changes", () => {
  it("lists open changes first, newest first, and replaces a change by id", () => {
    const list = sortChanges([
      change({ id: "old", status: "executed", created_at: "2026-12-18T09:00:00+00:00" }),
      change({ id: "new", status: "rejected", created_at: "2026-12-18T11:00:00+00:00" }),
      change({ id: "open" }),
    ]);
    expect(list.map((c) => c.id)).toEqual(["open", "new", "old"]);
    const after = upsertChange(list, change({ id: "open", status: "running", code: undefined }));
    expect(after.map((c) => [c.id, c.status])).toEqual([["open", "running"], ["new", "rejected"], ["old", "executed"]]);
  });

  it("a failed card sits below the newer card that ran after it, not above", () => {
    // the lab 5 spike: Switch to enforce failed (PassRole), then ran after the fix
    const failed = change({ id: "f", status: "failed", label: "Switch to enforce",
      created_at: "2026-12-20T07:38:00+00:00" });
    const ran = change({ id: "r", status: "executed", label: "Switch to enforce",
      created_at: "2026-12-20T07:41:00+00:00" });
    expect(sortChanges([failed, ran]).map((c) => c.id)).toEqual(["r", "f"]);
    expect(sortChanges([ran, failed]).map((c) => c.id)).toEqual(["r", "f"]);
    // a card arriving later (upsert) lands on top of the older failed one
    expect(upsertChange([failed], ran).map((c) => c.id)).toEqual(["r", "f"]);
  });

  it("offers Confirm only with the code typed, case-insensitively", () => {
    expect(codeMatches(" abc234 ", "ABC234")).toBe(true);
    expect(codeMatches("ABC235", "ABC234")).toBe(false);
    expect(codeMatches("", undefined)).toBe(false);
    expect(isPending(change({}))).toBe(true);
    expect(isPending(change({ code: undefined }))).toBe(false);
    expect(isPending(change({ status: "expired" }))).toBe(false);
  });

  it("a stopped run sorts with the open changes, and a plan reads one line per change", () => {
    const base = { conversation_id: "v", label: "x", command: "c", summary: "", decided_by: null,
      decided_at: null, expires_at: null, exit_code: null, result: null, kind: "enforce" as const };
    const sorted = sortChanges([
      { ...base, id: "a", status: "executed", created_at: "2026-12-18T10:00:00Z" },
      { ...base, id: "b", status: "unknown", created_at: "2026-12-18T09:00:00Z" },
    ]);
    expect(sorted.map((c) => c.id)).toEqual(["b", "a"]);
    expect(hasOutcome(sorted[0])).toBe(true);
    expect(changeTone("unknown")).toBe("orange");
    expect(planLines({ deployment: "d1", kind: "deploy", mode: "enforce",
      changes: [{ op: "delete", policy: "p0" }, { op: "engineMode", from: "LOG_ONLY", to: "ENFORCE" }] }))
      .toEqual(["delete policy=p0", "engineMode from=LOG_ONLY to=ENFORCE"]);
    expect(planLines(null)).toEqual([]);
    expect(planHead(null)).toBe("");
    // the plan's mode and engine head the card, so a Log-only plan cannot pass as Enforce
    expect(planHead({ deployment: "0002-deploy-v1", kind: "deploy", mode: "enforce",
      engine: { from: "LOG_ONLY", to: "ENFORCE", after: "ENFORCE" }, changes: [] }))
      .toBe("deployment 0002-deploy-v1 · mode enforce · engine LOG_ONLY → ENFORCE");
    expect(planHead({ deployment: "0001-deploy-v1", kind: "deploy", mode: "log-only",
      stop_enforcing: true, engine: { from: null, to: null, after: "LOG_ONLY" }, changes: [] }))
      .toBe("deployment 0001-deploy-v1 · mode log-only · stops enforcing · engine LOG_ONLY");
    expect(planHead({ deployment: "d1", kind: "deploy", mode: null, changes: [] }))
      .toBe("deployment d1 · mode -");
    // a delete's `from` is an object in the plugin's plan (seen live: `from=[object Object]`)
    expect(planLines({ deployment: "d2", kind: "remove", mode: null, changes: [
      { op: "delete", name: "pb_limit", from: { hash: "sha256:0123456789abcdef", enforcementMode: "ENFORCE" } },
      { op: "update", name: "pb_x", from: { hash: "abc" }, to: { enforcementMode: "LOG_ONLY" } },
      { op: "tag", name: "t", to: { other: 1 } },
    ] })).toEqual([
      "delete name=pb_limit from=ENFORCE (01234567)",
      "update name=pb_x from=abc to=LOG_ONLY",
      'tag name=t to={"other":1}',
    ]);
  });

  it("tones and result text", () => {
    expect(changeTone("pending")).toBe("orange");
    expect(changeTone("executed")).toBe("green");
    expect(changeTone("failed")).toBe("red");
    expect(changeTone("superseded")).toBe("gray");
    expect(resultText({ exitCode: 0 })).toContain('"exitCode": 0');
    expect(resultText("x".repeat(20), 10)).toBe(`${"x".repeat(10)}…`);
    expect(resultText(null)).toBe("");
  });
});

describe("greenlight tool rows", () => {
  it("a tool row waits for its answer, then says whether the call worked", () => {
    let rows = applyTurnEvent([], { event: "tool_call", data: { name: "greenlight_run" } });
    expect(rows).toEqual([{ role: "tool", text: "greenlight_run" }]);
    rows = applyTurnEvent(rows, { event: "tool_call", data: { name: "greenlight_read" } });
    rows = applyTurnEvent(rows, { event: "tool_result", data: { name: "greenlight_read", ok: true } });
    rows = applyTurnEvent(rows, { event: "tool_result", data: { name: "greenlight_run", ok: false } });
    expect(rows).toEqual([
      { role: "tool", text: "greenlight_run", ok: false },
      { role: "tool", text: "greenlight_read", ok: true },
    ]);
    // an answer with no call waiting changes nothing
    expect(applyTurnEvent(rows, { event: "tool_result", data: { name: "x", ok: true } })).toEqual(rows);
  });

  it("the stored transcript replays as the live thread did, tool rows included", () => {
    const rows = rowsFromTranscript([
      { role: "user", text: "规则", at: "" },
      { role: "assistant", text: "先读技能。", at: "" },
      { role: "tool", text: "greenlight_read", ok: true, at: "" },
      { role: "tool", text: "greenlight_run", ok: false, at: "" },
      // an old conversation has no tool rows, and a tool row stored without its answer has no ok
      { role: "tool", text: "greenlight_run", at: "" },
    ]);
    expect(rows).toEqual([
      { role: "user", text: "规则" },
      { role: "assistant", text: "先读技能。" },
      { role: "tool", text: "greenlight_read", ok: true },
      { role: "tool", text: "greenlight_run", ok: false },
      { role: "tool", text: "greenlight_run" },
    ]);
  });
});

describe("greenlight history", () => {
  it("names a status chip and a read-only line for each state", () => {
    expect(statusTone("awaiting")).toBe("orange");
    expect(statusTone("in_progress")).toBe("blue");
    expect(statusTone("completed")).toBe("green");
    expect(statusKey("awaiting")).toBe("v2.greenlight.history.status.awaiting");
    expect(readOnlyKey("reset")).toBe("v2.greenlight.history.readOnly.reset");
    expect(readOnlyKey("not_owner")).toBe("v2.greenlight.history.readOnly.not_owner");
    expect(readOnlyKey(null)).toBeNull();
  });

  it("offers Confirm and Reject only in a conversation the caller can continue", () => {
    expect(canDecide({ read_only: false })).toBe(true);
    expect(canDecide({ read_only: true })).toBe(false);
    expect(canDecide(null)).toBe(false);
  });

  it("reopens the server's pick once, and never over a conversation the URL names", () => {
    expect(reopenTarget(null, "c9", false)).toBe("c9");
    expect(reopenTarget("c1", "c9", false)).toBeNull();
    expect(reopenTarget(null, "c9", true)).toBeNull();
    expect(reopenTarget(null, null, false)).toBeNull();
  });

  it("reads a ledger start time (naive UTC) as UTC", () => {
    const text = formatStarted("2026-12-18T10:00:00");
    expect(text).toBe(formatStarted("2026-12-18T10:00:00+00:00"));
    expect(text).not.toBe("");
    expect(formatStarted(null)).toBe("");
  });
});

describe("greenlight Remove: the gateway started over", () => {
  const removed = (reset: unknown) => change({
    kind: "remove", status: "executed", code: undefined,
    result: { exitCode: 0, result: {}, gateway_reset: reset },
  });

  it("says the gateway started over and that its dashboard was deleted", () => {
    const notes = resetNotes(removed({ archived: ["a"], conversations: 2,
      dashboard: { name: "PolicyBuilder-gw", deleted: true } }));
    expect(notes.map((n) => [n.key, n.failed])).toEqual([
      ["v2.greenlight.resetDone", false], ["v2.greenlight.resetDashboardDeleted", false]]);
    expect(notes[1].values).toEqual({ name: "PolicyBuilder-gw" });
  });

  it("shows a dashboard that could not be deleted as a warning, not an error of the Remove", () => {
    const notes = resetNotes(removed({ archived: [], conversations: 0,
      dashboard: { name: "PolicyBuilder-gw", deleted: false, error: "ClientError AccessDenied" } }));
    expect(notes.map((n) => [n.key, n.failed])).toEqual([
      ["v2.greenlight.resetDone", false], ["v2.greenlight.resetDashboardFailed", true]]);
    expect(notes[1].values.error).toBe("ClientError AccessDenied");
  });

  it("says nothing for a dashboard that was already gone, or for any other change", () => {
    expect(resetNotes(removed({ dashboard: { name: "PolicyBuilder-gw", deleted: false } })).length).toBe(1);
    expect(resetNotes(change({ status: "executed", result: { exitCode: 0, result: {} } }))).toEqual([]);
    expect(resetNotes(change({ result: null }))).toEqual([]);
  });
});

describe("greenlight for a member who may only view", () => {
  it("deletes nothing, not even their own; an owner still can", () => {
    expect(canDelete({ owned: true, read_only_reason: "view_only" })).toBe(false);
    expect(canDelete({ owned: false, read_only_reason: "not_owner" })).toBe(false);
    expect(canDelete({ owned: true, read_only_reason: "reset" })).toBe(true);
    expect(canDelete({ owned: true, read_only_reason: null })).toBe(true);
  });

  it("still says that the gateway started over", () => {
    expect(startedOver({ started_over: true, read_only_reason: "view_only" })).toBe(true);
    expect(startedOver({ read_only_reason: "reset" })).toBe(true);
    expect(startedOver({ started_over: false, read_only_reason: "view_only" })).toBe(false);
  });

  it("swaps only the texts that ask the reader to act", () => {
    expect(readerKey("v2.greenlight.staleNote", true)).toBe("v2.greenlight.viewer.staleNote");
    expect(readerKey("v2.greenlight.staleNote", false)).toBe("v2.greenlight.staleNote");
    expect(readerKey("v2.greenlight.runClosed", true)).toBe("v2.greenlight.runClosed");
    expect(readerKey("v2.greenlight.history.status.awaiting", true)).toBe("v2.greenlight.viewer.history.status.awaiting");
  });

  it("has a text in both languages for every key it swaps to", async () => {
    const { default: en } = await import("../locales/en/common.json");
    const { default: zh } = await import("../locales/zh-CN/common.json");
    const at = (tree: unknown, key: string) =>
      key.split(".").reduce<unknown>((node, k) => (node as Record<string, unknown> | undefined)?.[k], tree);
    for (const name of VIEWER_TEXT) {
      for (const tree of [en, zh]) {
        expect(typeof at(tree, `v2.greenlight.${name}`), name).toBe("string");
        expect(typeof at(tree, `v2.greenlight.viewer.${name}`), name).toBe("string");
      }
    }
  });
});
