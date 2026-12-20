import { describe, expect, it } from "vitest";

import type { GreenlightChange } from "./api/greenlight";
import {
  applyTurnEvent,
  changeTone,
  codeMatches,
  hasOutcome,
  isPending,
  planHead,
  planLines,
  resultText,
  rowsFromTranscript,
  sortChanges,
  upsertChange,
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
