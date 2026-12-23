import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type {
  GreenlightChange,
  GreenlightConversation,
  GreenlightHistory,
  GreenlightHistoryItem,
  GreenlightPreview,
  GreenlightScopeChange,
} from "../../../lib/api/greenlight";
import { sortChanges } from "../../../lib/greenlight";
import { GreenlightChanges, GreenlightFactsCard, GreenlightGate, PreviewNotice } from "../Greenlight";
import { ChangeCard } from "./ChangeCard";
import { GreenlightEntryButton, offered } from "./GreenlightEntry";
import { GreenlightAllChanges, GreenlightHistoryList, GreenlightNotices } from "./History";
import { GreenlightReadThread } from "./Reader";
import { GreenlightThread } from "./Thread";

const change = (over: Partial<GreenlightChange> = {}): GreenlightChange => ({
  id: "c1", conversation_id: "v1", kind: "enforce", label: "Enforce",
  command: "sh scripts/run agentcore.deploy apply --project-dir /x --deployment d1 --answer act-2",
  summary: "Put version 1 on the refund gateway, enforced.",
  status: "pending", code: "K7P2QD", decided_by: null, decided_at: null,
  created_at: "2026-12-18T10:00:00+00:00", expires_at: null, exit_code: null, result: null,
  ...over,
});
const card = (c: GreenlightChange, busy: "confirm" | "reject" | null = null, error: string | null = null) =>
  renderToStaticMarkup(
    <ChangeCard change={c} busy={busy} error={error} onConfirm={() => undefined} onReject={() => undefined} />,
  );
const PREVIEW: GreenlightPreview = {
  region: "us-east-1", regions: ["us-east-1"], region_supported: true, account: "123456789012",
  account_allowlisted: null, access: "unknown", usable: true,
};
const FACTS = {
  scope: "refund_lab" as const,
  profile: "launchpad-greenlight", region: "us-east-1", account: "123456789012",
  gateway_id: "rw90-123456789012-refund-abcdefghij",
  gateway_arn: "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/rw90-123456789012-refund-abcdefghij",
  policy_engine_arn: "arn:aws:bedrock-agentcore:us-east-1:123456789012:policy-engine/eng",
  dashboard: "PolicyBuilder-rw90-123456789012-refund-abcdefghij",
  results_bucket: "launchpad-artifacts-123456789012-us-east-1",
  results_key_prefix: "greenlight/rw90-123456789012/", project_dir: "<project>",
};

const PLUGIN = {
  installed: true, version: "0.3.0", verified: false, usable: false, reason: "version" as const,
  expected_version: "0.2.2", allow_unverified: false,
};

describe("V2 Greenlight steward page", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });

  it("a pending change shows its kind, the model's explanation, the exact command and the code", () => {
    const html = card(change());
    expect(html).toContain("Enforce");
    expect(html).toContain("Waiting for you");
    expect(html).toContain("Put version 1 on the refund gateway, enforced.");
    expect(html).toContain("sh scripts/run agentcore.deploy apply --project-dir /x --deployment d1 --answer act-2");
    expect(html).toContain('data-testid="greenlight-change-code">K7P2QD<');
    expect(html).toContain('data-testid="greenlight-code-input"');
    // Confirm stays disabled until the code is typed; Reject is offered
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*data-testid="greenlight-confirm"/);
    expect(html).toMatch(/<button(?![^>]*disabled)[^>]*data-testid="greenlight-reject"/);
  });

  it("a decided change has no code and no buttons; a run shows its result", () => {
    const ran = card(change({
      status: "executed", code: undefined, decided_by: "admin", exit_code: 0,
      result: { exitCode: 0, result: { deployed: ["pb_1"] } },
    }));
    expect(ran).not.toContain("greenlight-change-code");
    expect(ran).not.toContain("greenlight-confirm");
    expect(ran).toContain("decided by admin");
    expect(ran).toContain("Result (exit code 0)");
    expect(ran).toContain("pb_1");
    const running = card(change({ status: "running", code: undefined }));
    expect(running).toContain("Running on the console");
    expect(running).not.toContain("greenlight-change-result");
    expect(card(change({ status: "rejected", code: undefined }))).toContain("Rejected");
  });

  it("an applied card says what became of its run, and what to do when it stays open", () => {
    const ran = (run: unknown) => card(change({
      status: "executed", code: undefined, decided_by: "admin", exit_code: 0,
      result: { exitCode: 0, result: {}, run },
    }));
    const closed = ran({ closed: true, id: "0004-enforce", status: "complete" });
    expect(closed).toContain('data-testid="greenlight-change-run"');
    expect(closed).toContain("run 0004-enforce was completed for you");
    const open = ran({ closed: false, reason: "deploy_unfinished" });
    expect(open).toContain("could not complete the run (deploy_unfinished)");
    expect(open).toContain("Tell the steward in the chat to close it");
    const failed = card(change({
      status: "failed", code: undefined, exit_code: 1,
      result: { exitCode: 1, result: {}, run: { closed: false, reason: "not_applied" } },
    }));
    expect(failed).toContain("The run stays open so this change can be retried");
    // an Approve, or a card from before this note, has no run line
    expect(card(change({ status: "executed", code: undefined, result: { exitCode: 0, result: {} } })))
      .not.toContain("greenlight-change-run");
  });

  it("the change list renders in the order it is given, so the page shows the newest first", () => {
    const html = renderToStaticMarkup(
      <GreenlightChanges
        changes={sortChanges([
          change({ id: "failed1", status: "failed", code: undefined, created_at: "2026-12-20T07:38:00+00:00" }),
          change({ id: "ran1", status: "executed", code: undefined, created_at: "2026-12-20T07:41:00+00:00" }),
        ])}
        acting={null} cardError={null} onConfirm={() => undefined} onReject={() => undefined}
      />,
    );
    expect(html.indexOf("greenlight-change-ran1")).toBeLessThan(html.indexOf("greenlight-change-failed1"));
  });

  it("a confirm in flight disables both buttons and shows its error", () => {
    const html = card(change(), "confirm", "The confirmation code does not match.");
    expect(html).toContain("Confirming…");
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*data-testid="greenlight-reject"/);
    expect(html).toContain("The confirmation code does not match.");
  });

  it("the change list explains an empty list", () => {
    const html = renderToStaticMarkup(
      <GreenlightChanges changes={[]} acting={null} cardError={null} onConfirm={() => undefined} onReject={() => undefined} />,
    );
    expect(html).toContain('data-testid="greenlight-no-changes"');
  });

  it("off, not installed, and with no scope, says what is missing", () => {
    const off = renderToStaticMarkup(<GreenlightGate status={{ enabled: false }} project="proj-test" />);
    expect(off).toContain('data-testid="greenlight-disabled"');
    expect(off).toContain("plugin");
    const base = { enabled: true as const, model_id: "m", preview: PREVIEW, refund_lab: null };
    const notInstalled = renderToStaticMarkup(
      <GreenlightGate status={{ ...base, installed: false }} project="refund-lab" />,
    );
    expect(notInstalled).toContain('data-testid="greenlight-not-installed"');
    expect(notInstalled).toContain('href="/agents/new"');
    const noScope = renderToStaticMarkup(<GreenlightGate status={{ ...base, installed: true }} project="p" />);
    expect(noScope).toContain('data-testid="greenlight-pick-gateway"');
    expect(noScope).toContain('href="/v2/governance"');
  });

  it("an apply card shows its stdin and the plan's own changes; a stopped run says it is not known", () => {
    const html = card(change({
      stdin: '{"keep": true}',
      plan: { deployment: "d1", kind: "deploy", mode: "enforce",
        engine: { from: "LOG_ONLY", to: "ENFORCE", after: "ENFORCE" },
        changes: [{ op: "create", name: "pb_refund_limit" }, { op: "engineMode", to: "ENFORCE" },
          { op: "delete", name: "pb_old", from: { hash: "sha256:feedbeef00", enforcementMode: "ENFORCE" } }] },
    }));
    expect(html).toContain('data-testid="greenlight-change-stdin">{&quot;keep&quot;: true}<');
    expect(html).toContain("deployment d1 · mode enforce · engine LOG_ONLY → ENFORCE");
    expect(html).toContain("create name=pb_refund_limit");
    expect(html).toContain("engineMode to=ENFORCE");
    expect(html).toContain("delete name=pb_old from=ENFORCE (feedbeef)");
    expect(html).not.toContain("[object Object]");
    const stopped = card(change({ status: "unknown", code: undefined, exit_code: 124,
      result: { exitCode: 124, result: { reason: "timeout" } } }));
    expect(stopped).toContain("Result unknown");
    expect(stopped).toContain('data-testid="greenlight-change-unknown"');
    expect(stopped).toContain('data-testid="greenlight-change-result"');
    const stale = card(change({ status: "stale", code: undefined, decided_by: "admin" }));
    expect(stale).toContain("Not run: the plan changed when it was confirmed.");
    expect(stale).not.toContain("admin");
    expect(stale).toContain("No longer valid");
    expect(stale).toContain('data-testid="greenlight-change-stale"');
    expect(stale).not.toContain('data-testid="greenlight-change-confirm"');
  });

  it("refuses an unreviewed plugin release and warns about an allowed one", () => {
    const base = { enabled: true as const, model_id: "m", preview: PREVIEW, refund_lab: null, installed: true };
    const refused = renderToStaticMarkup(<GreenlightGate status={{ ...base, plugin: PLUGIN }} project="p" />);
    expect(refused).toContain('data-testid="greenlight-plugin-unverified"');
    expect(refused).toContain("0.3.0");
    expect(refused).not.toContain('data-testid="greenlight-pick-gateway"');
    const allowed = renderToStaticMarkup(
      <GreenlightGate status={{ ...base, plugin: { ...PLUGIN, usable: true, allow_unverified: true } }} project="p" />,
    );
    expect(allowed).toContain('data-testid="greenlight-plugin-allowed"');
    expect(allowed).toContain('data-testid="greenlight-pick-gateway"');
    const fine = renderToStaticMarkup(
      <GreenlightGate status={{ ...base, plugin: { ...PLUGIN, version: "0.2.2", verified: true, usable: true, reason: null } }} project="p" />,
    );
    expect(fine).not.toContain("greenlight-plugin-");
  });

  it("says why the preview cannot be used before any call fails", () => {
    expect(renderToStaticMarkup(<PreviewNotice preview={PREVIEW} />)).toBe("");
    const region = renderToStaticMarkup(
      <PreviewNotice preview={{ ...PREVIEW, region: "us-west-2", region_supported: false, usable: false }} />,
    );
    expect(region).toContain("us-west-2");
    expect(region).toContain("us-east-1");
    const listed = renderToStaticMarkup(
      <PreviewNotice preview={{ ...PREVIEW, account_allowlisted: false, usable: false }} />,
    );
    expect(listed).toContain("allowlist");
    const denied = renderToStaticMarkup(
      <PreviewNotice preview={{ ...PREVIEW, access: "denied", usable: false }} />,
    );
    expect(denied).toContain("refused");
  });

  it("the facts card names the scope's fixed resources", () => {
    const html = renderToStaticMarkup(
      <GreenlightFactsCard scope={{ model_id: "global.openai.gpt-6.1-sol", facts: { ...FACTS, scope: "gateway" }, preview: PREVIEW }} />,
    );
    expect(html).toContain("Managed gateway");
    expect(html).toContain("global.openai.gpt-6.1-sol");
    expect(html).toContain("PolicyBuilder-rw90-123456789012-refund-abcdefghij");
    expect(html).toContain("s3://launchpad-artifacts-123456789012-us-east-1/greenlight/rw90-123456789012/");
  });

  it("the thread renders the learner, the steward, tool calls, Launchpad notes and errors", () => {
    const html = renderToStaticMarkup(
      <GreenlightThread
        rows={[
          { role: "user", text: "refunds never exceed the order amount" },
          { role: "tool", text: "greenlight_run" },
          { role: "assistant", text: "Proposed **two** policies.", streaming: true },
          { role: "launchpad", text: "the turn failed: x" },
          { role: "error", text: "busy" },
        ]}
        busy={false}
        input=""
        onInput={() => undefined}
        onSend={() => undefined}
      />,
    );
    expect(html).toContain("refunds never exceed the order amount");
    expect(html).toContain("ran a Greenlight action");
    expect(html).toContain("<strong>two</strong>");
    expect(html).toContain('data-testid="greenlight-streaming"');
    expect(html).toContain('data-testid="greenlight-note"');
    expect(html).toContain('data-testid="greenlight-error"');
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*data-testid="greenlight-send"/);
  });

  it("renders in Chinese too", async () => {
    await i18n.changeLanguage("zh-CN");
    try {
      expect(card(change())).toContain("等你确认");
      expect(card(change())).toContain("一次性确认码");
    } finally {
      await i18n.changeLanguage("en");
    }
  });
});

describe("governance entry into Greenlight", () => {
  beforeAll(async () => {
    await i18n.changeLanguage("en");
  });

  it("shows nothing while Greenlight is off, and needs a managed gateway with an engine", async () => {
    const { GreenlightEntryButton } = await import("./GreenlightEntry");
    const { greenlightPath } = await import("../../../lib/greenlight");
    expect(renderToStaticMarkup(<GreenlightEntryButton enabled={false} ready onOpen={() => undefined} />)).toBe("");
    const ready = renderToStaticMarkup(<GreenlightEntryButton enabled ready onOpen={() => undefined} />);
    expect(ready).toMatch(/<button(?![^>]*disabled)[^>]*data-testid="v2-governance-greenlight"/);
    const notReady = renderToStaticMarkup(<GreenlightEntryButton enabled ready={false} onOpen={() => undefined} />);
    expect(notReady).toMatch(/<button[^>]*disabled=""[^>]*data-testid="v2-governance-greenlight"/);
    expect(greenlightPath("gw 1")).toBe("/v2/greenlight?gateway=gw%201");
  });
});

const entry = (over: Partial<GreenlightHistoryItem> = {}): GreenlightHistoryItem => ({
  id: "h1", title: "A refund never exceeds the order", owner: "ana", owned: true,
  status: "in_progress", read_only: false, read_only_reason: null, context_lost: false,
  scope: { kind: "gateway", gateway_id: "orders-gw-abcdefghij" },
  created_at: "2026-12-18T10:00:00", last_activity_at: "2026-12-18T10:30:00+00:00", ...over,
});
const historyOf = (items: GreenlightHistoryItem[], ready = true): GreenlightHistory => ({
  items, resume: null, memory: { wanted: true, configured: ready, ready },
});
const conversationOf = (over: Partial<GreenlightConversation> = {}): GreenlightConversation => ({
  ...entry(), busy: false, transcript: [], pending_changes: [], memory_backed: true, ...over,
});

describe("V2 Greenlight history", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });

  it("lists the gateway's conversations with who started them, when, and the status", () => {
    const html = renderToStaticMarkup(
      <GreenlightHistoryList
        history={historyOf([
          entry({ id: "mine", title: "My rule", status: "awaiting" }),
          entry({ id: "theirs", title: "Ben's rule", owned: false, owner: "ben", status: "completed" }),
        ])}
        currentId="mine" onOpen={() => undefined} onDelete={async () => undefined}
      />,
    );
    expect(html).toContain("My rule");
    expect(html).toContain("started by ben");
    expect(html).toContain("Awaiting confirmation");
    expect(html).toContain("Completed");
    expect(html).toContain('data-testid="greenlight-history-delete-mine"');
    expect(html).not.toContain('data-testid="greenlight-history-delete-theirs"');
    expect(html).toMatch(/class="current"[^>]*data-testid="greenlight-history-mine"/);
  });

  it("marks a conversation whose gateway started over", () => {
    const html = renderToStaticMarkup(
      <GreenlightHistoryList
        history={historyOf([entry({ id: "old", read_only: true, read_only_reason: "reset" }), entry({ id: "new" })])}
        currentId={null} onOpen={() => undefined} onDelete={async () => undefined}
      />,
    );
    expect(html.match(/greenlight-history-reset/g)).toHaveLength(1);
    expect(html).toContain("Gateway started over");
  });

  it("explains a read-only conversation, a forgotten start and a Memory that is down", () => {
    const notice = (conversation: GreenlightConversation, history = historyOf([])) =>
      renderToStaticMarkup(<GreenlightNotices conversation={conversation} history={history} />);
    expect(notice(conversationOf({ read_only: true, read_only_reason: "reset" })))
      .toContain("This gateway has started over; this conversation is read-only");
    expect(notice(conversationOf({ read_only: true, read_only_reason: "not_owner", owner: "ben" })))
      .toContain("ben started this conversation");
    expect(notice(conversationOf({ context_lost: true })))
      .toContain("The assistant doesn&#x27;t remember the earlier part of this conversation");
    expect(notice(conversationOf(), historyOf([], false))).toContain("greenlight-memory-down");
    // a completed conversation of the caller's own can still be continued: no read-only notice
    expect(notice(conversationOf({ status: "completed" }))).not.toContain("greenlight-readonly");
    expect(notice(conversationOf())).not.toContain("greenlight-readonly");
  });

  it("a read-only conversation's cards offer no Confirm or Reject", () => {
    const open = renderToStaticMarkup(
      <GreenlightChanges changes={[change()]} acting={null} cardError={null}
        onConfirm={() => undefined} onReject={() => undefined} />,
    );
    expect(open).toContain("greenlight-confirm");
    const readOnly = renderToStaticMarkup(
      <GreenlightChanges changes={[change()]} acting={null} cardError={null} readOnly
        onConfirm={() => undefined} onReject={() => undefined} />,
    );
    expect(readOnly).not.toContain("greenlight-confirm");
    expect(readOnly).toContain("Enforce");
  });

  it("the thread marks a tool call that failed", () => {
    const html = renderToStaticMarkup(
      <GreenlightThread
        rows={[{ role: "tool", text: "greenlight_read", ok: true }, { role: "tool", text: "greenlight_run", ok: false }]}
        busy={false} input="" onInput={() => undefined} onSend={() => undefined}
      />,
    );
    expect(html.match(/data-testid="greenlight-tool-failed"/g)).toHaveLength(1);
  });

  it("a Remove card says the gateway started over, and warns when its dashboard was not deleted", () => {
    const removed = (dashboard: unknown) => card(change({
      kind: "remove", status: "executed", code: undefined, exit_code: 0,
      result: { exitCode: 0, result: {}, gateway_reset: { archived: ["x"], conversations: 1, dashboard } },
    }));
    const ok = removed({ name: "PolicyBuilder-gw", deleted: true });
    expect(ok).toContain("This gateway started over");
    expect(ok).toContain("dashboard PolicyBuilder-gw was deleted");
    expect(ok).not.toContain("greenlight-change-reset-failed");
    const failed = removed({ name: "PolicyBuilder-gw", deleted: false, error: "ClientError AccessDenied" });
    expect(failed).toContain('data-testid="greenlight-change-reset-failed"');
    expect(failed).toContain("could not be deleted (ClientError AccessDenied)");
    expect(failed).toContain("The Remove is done");
  });

  it("lists every change on the gateway with a link to its conversation", () => {
    const scoped = (over: Partial<GreenlightScopeChange> = {}): GreenlightScopeChange => ({
      ...change({ id: "x1", status: "executed", code: undefined }),
      conversation: { id: "h1", exists: true, title: "My rule", owner: "ana" }, ...over,
    });
    const html = renderToStaticMarkup(
      <GreenlightAllChanges
        changes={[scoped(), scoped({ id: "x2", conversation: { id: "h2", exists: false, title: "", owner: null } })]}
        onOpen={() => undefined}
      />,
    );
    expect(html).toContain('data-testid="greenlight-view-x1"');
    expect(html).toContain("View conversation");
    expect(html).not.toContain("greenlight-view-x2");
    expect(html).toContain("The conversation was deleted");
    expect(html).not.toContain("greenlight-confirm");
  });
});

describe("V2 Greenlight: admin_only and isolation", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });
  const gate = (status: Parameters<typeof GreenlightGate>[0]["status"]) =>
    renderToStaticMarkup(<MemoryRouter><GreenlightGate status={status} project="p" /></MemoryRouter>);
  const on = { enabled: true as const, installed: true, model_id: "m", preview: PREVIEW, refund_lab: null };

  it("says it is for administrators, and offers no way in from governance", () => {
    expect(gate({ enabled: true, restricted: true })).toContain("greenlight-admin-only");
    expect(offered({ enabled: true, restricted: true })).toBe(false);
    expect(offered({ enabled: false })).toBe(false);
    expect(offered(on)).toBe(true);
  });

  it("says why nothing runs when the isolation does not verify, and nothing when it does", () => {
    const bad = gate({ ...on, isolation: { configured: true, ready: false, reason: "launcher missing", credentials: "unknown" } });
    expect(bad).toContain("greenlight-isolation-unavailable");
    expect(bad).toContain("launcher missing");
    const good = gate({ ...on, isolation: { configured: true, ready: true, reason: null, credentials: "ok" } });
    expect(good).not.toContain("greenlight-isolation-unavailable");
    expect(gate({ ...on, isolation: { configured: false } })).toContain("greenlight-pick-gateway");
  });
});

/** What a member who may only view must never be offered, whatever the page shows. */
const OPERATING = [
  "greenlight-new", "greenlight-input", "greenlight-send", "greenlight-confirm", "greenlight-reject",
  "greenlight-change-confirm", "greenlight-change-code", "greenlight-code-input", "greenlight-history-delete",
];
const offersNothing = (html: string) => {
  for (const id of OPERATING) expect(html).not.toContain(`data-testid="${id}`);
  expect(html).not.toContain("K7P2QD");
  expect(html).not.toContain("<input");
  expect(html).not.toContain("<textarea");
};

describe("V2 Greenlight: members_read", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });
  const gate = (status: Parameters<typeof GreenlightGate>[0]["status"], gatewayId?: string) =>
    renderToStaticMarkup(<MemoryRouter><GreenlightGate status={status} project="p" gatewayId={gatewayId} /></MemoryRouter>);
  const viewer = { enabled: true as const, read_only: true as const, refund_lab: false };
  const admin = { enabled: true as const, installed: true, model_id: "m", preview: PREVIEW, refund_lab: null };
  const theirs = { read_only: true, read_only_reason: "view_only" as const };

  it("a member's page is marked read-only and has the history, the thread and the changes", () => {
    for (const html of [gate(viewer, "orders-gw-abcdefghij"), gate({ ...viewer, refund_lab: true })]) {
      expect(html).toContain('data-testid="greenlight-view-only"');
      expect(html).toContain("Read only.");
      expect(html).toContain('data-testid="greenlight-history-card"');
      expect(html).toContain("Choose a conversation from the history to read it.");
      expect(html).toContain("All changes on this gateway");
      expect(html).toContain("Each runs only after an administrator confirms it");
      expect(html).not.toContain("greenlight-facts");
      expect(html).not.toContain("greenlight-members-read");
      offersNothing(html);
    }
    const pick = gate(viewer);
    expect(pick).toContain('data-testid="greenlight-pick-gateway"');
    expect(pick).toContain("choose View Greenlight");
    offersNothing(pick);
  });

  it("the history offers no Delete, also on a conversation the member started", () => {
    const html = renderToStaticMarkup(
      <GreenlightHistoryList currentId={null} onOpen={() => undefined} history={{ resume: null, items: [
        entry({ id: "own", status: "awaiting", started_over: true, ...theirs }),
        entry({ id: "other", owned: false, owner: "ben", ...theirs })] }}
        onDelete={async () => undefined} />,
    );
    offersNothing(html);
    expect(html).toContain("Waiting for an administrator");
    expect(html).toContain("started by ben");
    expect(html.match(/greenlight-history-reset/g)).toHaveLength(1);
  });

  it("a conversation reads with who asked, and says why there is no composer", () => {
    const thread = (over: Partial<GreenlightConversation>) => renderToStaticMarkup(
      <GreenlightReadThread conversation={conversationOf({ ...theirs, ...over })}
        rows={[{ role: "user", text: "cap refunds" }, { role: "assistant", text: "Proposed." }]} />,
    );
    const html = thread({ owned: false, owner: "ben" });
    expect(html).toContain('<div class="who">ben</div>');
    expect(html).toContain('data-reason="view_only"');
    expect(html).toContain("Members can only view this conversation.");
    offersNothing(html);
    expect(thread({ owned: true })).toContain('<div class="who">You</div>');
  });

  it("a waiting change waits for an administrator, even if a code were sent", () => {
    for (const code of [undefined, "K7P2QD"]) {
      const html = renderToStaticMarkup(<ChangeCard change={change({ code })} busy={null} error={null} viewOnly />);
      expect(html).toContain("Waiting for an administrator");
      expect(html).toContain("sh scripts/run agentcore.deploy apply");
      expect(html).not.toContain("runs on confirm");
      offersNothing(html);
    }
    const all = renderToStaticMarkup(<GreenlightAllChanges viewOnly onOpen={() => undefined} changes={[
      { ...change({ code: undefined }), conversation: { id: "v1", exists: true, title: "t", owner: "ben" } }]} />);
    expect(all).toContain("Waiting for an administrator");
    expect(all).toContain('data-testid="greenlight-view-c1"');
    offersNothing(all);
  });

  it("no card asks the member to do something", () => {
    const run = (value: unknown) => ({ exitCode: 1, result: {}, run: value });
    const cards = [
      change({ status: "stale" }), change({ status: "unknown", exit_code: 124 }),
      change({ status: "failed", result: run({ closed: false, reason: "not_applied" }) }),
      change({ status: "executed", result: run({ closed: false, reason: "deploy_unfinished" }) }),
      change({ status: "executed", result: { exitCode: 0, gateway_reset: { dashboard: { name: "PB", error: "denied" } } } }),
    ].map((c) => renderToStaticMarkup(<ChangeCard change={{ ...c, code: undefined }} busy={null} error={null} viewOnly />));
    for (const html of cards) expect(html).not.toMatch(/tell the steward|ask the steward|delete that dashboard|before you do/i);
    expect(cards[3]).toContain("could not complete the steward&#x27;s run (deploy_unfinished)");
  });

  it("an administrator is told that members can read, only while they can", () => {
    const on = gate({ ...admin, admin_only: true, members_read: true }, "orders-gw-abcdefghij");
    expect(on).toContain('data-testid="greenlight-members-read"');
    expect(on).toContain("Members can read everything on this page");
    expect(gate({ ...admin, admin_only: true, members_read: false }, "orders-gw-abcdefghij"))
      .not.toContain("greenlight-members-read");
  });

  it("governance offers View to a member, whatever the gateway has now", () => {
    expect(offered(viewer)).toBe(true);
    const view = renderToStaticMarkup(<GreenlightEntryButton enabled ready={false} viewOnly onOpen={() => undefined} />);
    expect(view).toMatch(/<button(?![^>]*disabled)[^>]*data-testid="v2-governance-greenlight"/);
    expect(view).toContain("View Greenlight");
    expect(renderToStaticMarkup(<GreenlightEntryButton enabled ready onOpen={() => undefined} />)).not.toContain("View");
  });

  it("reads in Chinese too", async () => {
    await i18n.changeLanguage("zh-CN");
    try {
      expect(gate(viewer, "gw")).toContain("只读。");
      expect(renderToStaticMarkup(<ChangeCard change={change({ code: undefined })} busy={null} error={null} viewOnly />))
        .toContain("等待管理员确认");
    } finally {
      await i18n.changeLanguage("en");
    }
  });
});
