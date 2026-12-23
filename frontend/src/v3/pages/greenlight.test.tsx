import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../i18n";
import type {
  GreenlightChange,
  GreenlightConversation,
  GreenlightHistory,
  GreenlightHistoryItem,
  GreenlightPreview,
  GreenlightScopeChange,
} from "../../lib/api/greenlight";
import { sortChanges } from "../../lib/greenlight";
import { hostedGroups, v3TwinOf } from "../nav";
import { V3GreenlightHistory, V3GreenlightNotices } from "./greenlight-history";
import {
  V3ChangeCard,
  V3GreenlightAllChanges,
  V3GreenlightChanges,
  V3GreenlightFacts,
  V3GreenlightGate,
  V3GreenlightReadThread,
  V3GreenlightThread,
  V3PreviewNotice,
} from "./Greenlight";

const change = (over: Partial<GreenlightChange> = {}): GreenlightChange => ({
  id: "c1", conversation_id: "v1", kind: "switch_to_enforce", label: "Switch to enforce",
  command: "sh scripts/run agentcore.deploy apply --project-dir /x --deployment d2 --answer act-9",
  summary: "Switch the gateway's engine from log only to enforce.",
  status: "pending", code: "Q4WX7M", decided_by: null, decided_at: null,
  created_at: "2026-12-18T10:00:00+00:00", expires_at: null, exit_code: null, result: null,
  ...over,
});
const PREVIEW: GreenlightPreview = {
  region: "us-east-1", regions: ["us-east-1"], region_supported: true, account: "111122223333",
  account_allowlisted: null, access: "unknown", usable: true,
};
const FACTS = {
  scope: "gateway" as const, profile: "launchpad-greenlight", region: "us-east-1", account: "111122223333",
  gateway_id: "orders-gw-abcdefghij", gateway_arn: "arn:gw", policy_engine_arn: "arn:engine",
  dashboard: "PolicyBuilder-orders-gw-abcdefghij", results_bucket: "launchpad-artifacts-x",
  results_key_prefix: "greenlight/orders-gw-abcdefghij/", project_dir: "<project>",
};
const card = (c: GreenlightChange, busy: "confirm" | "reject" | null = null) =>
  renderToStaticMarkup(<V3ChangeCard change={c} busy={busy} error={null} onConfirm={() => undefined} onReject={() => undefined} />);
const router = (node: JSX.Element) => renderToStaticMarkup(<MemoryRouter>{node}</MemoryRouter>);

describe("V3 Greenlight page", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });

  it("a pending change shows its command, explanation and code; Confirm waits for the code", () => {
    const html = card(change());
    expect(html).toContain("Switch to enforce");
    expect(html).toContain("Switch the gateway&#x27;s engine from log only to enforce.");
    expect(html).toContain("sh scripts/run agentcore.deploy apply --project-dir /x --deployment d2 --answer act-9");
    expect(html).toContain('data-testid="v3-greenlight-change-code">Q4WX7M<');
    // V3 keeps a disabled button focusable and says why (guided-console §4)
    expect(html).toMatch(/aria-disabled="true"[^>]*data-testid="v3-greenlight-confirm"/);
    expect(html).toContain("Type the change&#x27;s code first.");
    expect(html).toContain('data-testid="v3-greenlight-reject"');
  });

  it("a ran change shows who decided and the plugin's answer", () => {
    const html = card(change({ status: "executed", code: undefined, decided_by: "admin", exit_code: 0,
      result: { exitCode: 0, result: { engine: "ENFORCE" } } }));
    expect(html).not.toContain("v3-greenlight-confirm");
    expect(html).toContain("decided by admin");
    expect(html).toContain("Result (exit code 0)");
    expect(html).toContain("ENFORCE");
  });

  it("an applied card says what became of its run", () => {
    const ran = (run: unknown) => card(change({
      status: "executed", code: undefined, decided_by: "admin", exit_code: 0,
      result: { exitCode: 0, result: {}, run },
    }));
    expect(ran({ closed: true, id: "0004-enforce", status: "complete" }))
      .toContain("run 0004-enforce was completed for you");
    const open = ran({ closed: false, reason: "change_waiting" });
    expect(open).toContain('data-testid="v3-greenlight-change-run"');
    expect(open).toContain("could not complete the run (change_waiting)");
    expect(card(change({ status: "executed", code: undefined, result: { exitCode: 0, result: {} } })))
      .not.toContain("v3-greenlight-change-run");
  });

  it("the change list shows the newest card first, a failed attempt below the one that ran after it", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightChanges
        changes={sortChanges([
          change({ id: "failed1", status: "failed", code: undefined, created_at: "2026-12-20T07:38:00+00:00" }),
          change({ id: "ran1", status: "executed", code: undefined, created_at: "2026-12-20T07:41:00+00:00" }),
        ])}
        acting={null} cardError={null} onConfirm={() => undefined} onReject={() => undefined}
      />,
    );
    expect(html.indexOf("v3-greenlight-change-ran1")).toBeLessThan(html.indexOf("v3-greenlight-change-failed1"));
  });

  it("an apply card shows stdin, the plan and a stopped run; an unreviewed plugin is refused", () => {
    const html = card(change({
      stdin: '{"a": 1}',
      plan: { deployment: "d1", kind: "engine", mode: null,
        engine: { from: "LOG_ONLY", to: "ENFORCE", after: "ENFORCE" }, changes: [{ op: "engineMode", to: "ENFORCE" },
        { op: "delete", name: "pb_old", from: { hash: "sha256:feedbeef00", enforcementMode: "ENFORCE" } }] },
    }));
    expect(html).toContain('data-testid="v3-greenlight-change-stdin"');
    expect(html).toContain("deployment d1 · mode - · engine LOG_ONLY → ENFORCE");
    expect(html).toContain("engineMode to=ENFORCE");
    expect(html).toContain("delete name=pb_old from=ENFORCE (feedbeef)");
    expect(html).not.toContain("[object Object]");
    const stopped = card(change({ status: "unknown", code: undefined }));
    expect(stopped).toContain('data-testid="v3-greenlight-change-unknown"');
    const stale = card(change({ status: "stale", code: undefined, decided_by: "admin" }));
    expect(stale).toContain("Not run: the plan changed when it was confirmed.");
    expect(stale).not.toContain("admin");
    expect(stale).toContain('data-testid="v3-greenlight-change-stale"');
    expect(stale).not.toContain('data-testid="v3-greenlight-confirm"');
    const base = { enabled: true as const, model_id: "m", preview: PREVIEW, refund_lab: null, installed: true };
    const plugin = { installed: true, version: "0.3.0", verified: false, usable: false,
      reason: "version" as const, expected_version: "0.2.2", allow_unverified: false };
    expect(router(<V3GreenlightGate status={{ ...base, plugin }} project="p" />)).toContain("v3-greenlight-plugin-unverified");
    const allowed = router(<V3GreenlightGate status={{ ...base, plugin: { ...plugin, usable: true } }} project="p" />);
    expect(allowed).toContain("v3-greenlight-plugin-allowed");
    expect(allowed).toContain("v3-greenlight-pick-gateway");
  });

  it("gates: off, not installed, no scope", () => {
    expect(router(<V3GreenlightGate status={{ enabled: false }} project="p" />)).toContain("v3-greenlight-disabled");
    const base = { enabled: true as const, model_id: "m", preview: PREVIEW, refund_lab: null };
    expect(router(<V3GreenlightGate status={{ ...base, installed: false }} project="p" />)).toContain('href="/agents/new"');
    const pick = router(<V3GreenlightGate status={{ ...base, installed: true }} project="p" />);
    expect(router(<V3GreenlightGate status={{ enabled: true, restricted: true }} project="p" />)).toContain("v3-greenlight-admin-only");
    const unready = { configured: true as const, ready: false, reason: "launcher missing", credentials: "unknown" };
    expect(router(<V3GreenlightGate status={{ ...base, installed: true, isolation: unready }} project="p" />))
      .toContain("v3-greenlight-isolation-unavailable");
    expect(pick).toContain("v3-greenlight-pick-gateway");
    expect(pick).toContain('href="/v3/governance"');
  });

  it("the preview notice, the facts and an empty change list", () => {
    expect(renderToStaticMarkup(<V3PreviewNotice preview={PREVIEW} />)).toBe("");
    expect(renderToStaticMarkup(
      <V3PreviewNotice preview={{ ...PREVIEW, region: "eu-west-1", region_supported: false, usable: false }} />,
    )).toContain("eu-west-1");
    const facts = renderToStaticMarkup(<V3GreenlightFacts scope={{ model_id: "global.openai.gpt-6.1-sol", facts: FACTS, preview: PREVIEW }} />);
    expect(facts).toContain("Managed gateway");
    expect(facts).toContain("s3://launchpad-artifacts-x/greenlight/orders-gw-abcdefghij/");
    expect(renderToStaticMarkup(
      <V3GreenlightChanges changes={[]} acting={null} cardError={null} onConfirm={() => undefined} onReject={() => undefined} />,
    )).toContain("v3-greenlight-no-changes");
  });

  it("the thread, and a composer that says why it is off", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightThread
        rows={[{ role: "user", text: "rule" }, { role: "tool", text: "greenlight_run" },
          { role: "assistant", text: "**two** policies", streaming: true }]}
        busy={false} input="" blocked="A turn is still running in this conversation."
        onInput={() => undefined} onSend={() => undefined}
      />,
    );
    expect(html).toContain("ran a Greenlight action");
    expect(html).toContain("<strong>two</strong>");
    expect(html).toContain("v3-greenlight-streaming");
    expect(html).toContain("A turn is still running in this conversation.");
  });

  it("the rail lists Greenlight with its New tag and opens the V3 page", () => {
    const item = hostedGroups(false).flatMap((g) => g.items).find((i) => i.railKey === "/v2/greenlight");
    expect(item?.to).toBe("/v3/greenlight");
    expect(item?.isNew).toBe(true);
    expect(v3TwinOf("/v2/greenlight", "?gateway=gw1")).toBe("/v3/greenlight?gateway=gw1");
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
const noop = async () => undefined;

describe("V3 Greenlight history", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });

  it("lists the gateway's conversations: title, who started it, when, and the status", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightHistory
        history={historyOf([
          entry({ id: "mine", title: "My rule", owned: true, status: "awaiting" }),
          entry({ id: "theirs", title: "Ben's rule", owned: false, owner: "ben", status: "completed" }),
          entry({ id: "going", title: "Another", status: "in_progress" }),
        ])}
        currentId="mine" onOpen={() => undefined} onDelete={noop}
      />,
    );
    expect(html).toContain("My rule");
    expect(html).toContain("started by ben");
    expect(html).toContain("Awaiting confirmation");
    expect(html).toContain("Completed");
    expect(html).toContain("In progress");
    expect(html.match(/>You</g)).toHaveLength(2);
    expect(html).toContain('data-testid="v3-greenlight-history-mine"');
    expect(html).toMatch(/data-current="true"[^>]*data-testid="v3-greenlight-history-mine"/);
    // only a conversation of the caller's can be deleted
    expect(html).toContain('data-testid="v3-greenlight-history-delete-mine"');
    expect(html).not.toContain('data-testid="v3-greenlight-history-delete-theirs"');
  });

  it("a Remove card says the gateway started over, and warns when its dashboard was not deleted", () => {
    const removed = (dashboard: unknown) => card(change({
      kind: "remove", status: "executed", code: undefined, exit_code: 0,
      result: { exitCode: 0, result: {}, gateway_reset: { archived: ["x"], conversations: 1, dashboard } },
    }));
    expect(removed({ name: "PolicyBuilder-gw", deleted: true })).toContain("dashboard PolicyBuilder-gw was deleted");
    const failed = removed({ name: "PolicyBuilder-gw", deleted: false, error: "ClientError AccessDenied" });
    expect(failed).toContain('data-testid="v3-greenlight-change-reset-failed"');
    expect(failed).toContain("could not be deleted (ClientError AccessDenied)");
  });

  it("marks a conversation whose gateway started over", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightHistory
        history={historyOf([entry({ id: "old", read_only: true, read_only_reason: "reset" }), entry({ id: "new" })])}
        currentId={null} onOpen={() => undefined} onDelete={noop}
      />,
    );
    expect(html.match(/v3-greenlight-history-reset/g)).toHaveLength(1);
    expect(html).toContain("Gateway started over");
  });

  it("says so when the gateway has no conversation yet", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightHistory history={historyOf([])} currentId={null} onOpen={() => undefined} onDelete={noop} />,
    );
    expect(html).toContain("No conversations on this gateway yet.");
  });

  it("explains why a conversation can only be read", () => {
    const notice = (conversation: GreenlightConversation) =>
      renderToStaticMarkup(<V3GreenlightNotices conversation={conversation} history={historyOf([])} />);
    const reset = notice(conversationOf({ read_only: true, read_only_reason: "reset" }));
    expect(reset).toContain("This gateway has started over; this conversation is read-only");
    expect(reset).toContain('data-reason="reset"');
    expect(notice(conversationOf({ read_only: true, read_only_reason: "not_owner", owner: "ben", owned: false })))
      .toContain("ben started this conversation, so you can only read it.");
    // a completed conversation of the caller's own is not read-only: no notice, the thread stays open
    expect(notice(conversationOf({ status: "completed" }))).not.toContain("v3-greenlight-readonly");
    expect(notice(conversationOf())).not.toContain("v3-greenlight-readonly");
  });

  it("says what the assistant no longer remembers, and that the Memory is down, without blocking", () => {
    const lost = renderToStaticMarkup(
      <V3GreenlightNotices conversation={conversationOf({ context_lost: true, memory_backed: false })}
        history={historyOf([])} />,
    );
    expect(lost).toContain("The assistant doesn&#x27;t remember the earlier part of this conversation");
    expect(lost).not.toContain("v3-greenlight-memory-down");
    const down = renderToStaticMarkup(
      <V3GreenlightNotices conversation={conversationOf()} history={historyOf([], false)} />,
    );
    expect(down).toContain('data-testid="v3-greenlight-memory-down"');
    expect(down).toContain("Conversations still work");
  });

  it("a read-only conversation's cards offer no Confirm or Reject", () => {
    const pending = change();
    const open = renderToStaticMarkup(
      <V3GreenlightChanges changes={[pending]} acting={null} cardError={null}
        onConfirm={() => undefined} onReject={() => undefined} />,
    );
    expect(open).toContain("v3-greenlight-confirm");
    const readOnly = renderToStaticMarkup(
      <V3GreenlightChanges changes={[pending]} acting={null} cardError={null} readOnly
        onConfirm={() => undefined} onReject={() => undefined} />,
    );
    expect(readOnly).not.toContain("v3-greenlight-confirm");
    expect(readOnly).not.toContain("v3-greenlight-change-code");
    expect(readOnly).toContain("Switch to enforce");
  });

  it("the thread replays tool calls as the live thread showed them, a failed one marked", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightThread
        rows={[
          { role: "user", text: "规则" },
          { role: "tool", text: "greenlight_read", ok: true },
          { role: "tool", text: "greenlight_run", ok: false },
        ]}
        busy={false} input="" blocked={null} onInput={() => undefined} onSend={() => undefined}
      />,
    );
    expect(html).toContain("read the skill");
    expect(html).toContain("ran a Greenlight action");
    expect(html.match(/data-testid="v3-greenlight-tool-failed"/g)).toHaveLength(1);
    expect(html).toMatch(/data-testid="v3-greenlight-tool" data-ok="true"/);
  });
});

describe("V3 Greenlight, all changes on the gateway", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });

  const scoped = (over: Partial<GreenlightScopeChange> = {}): GreenlightScopeChange => ({
    ...change({ id: "x1", status: "executed", code: undefined, decided_by: "ana" }),
    conversation: { id: "h1", exists: true, title: "My rule", owner: "ana" }, ...over,
  });

  it("each card links to the conversation that produced it; the list has no Confirm", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightAllChanges
        changes={[scoped(), scoped({ id: "x2", status: "pending", code: "ABC234" })]}
        onOpen={() => undefined}
      />,
    );
    expect(html).toContain('data-testid="v3-greenlight-view-x1"');
    expect(html).toContain("View conversation");
    expect(html).toContain("started by ana");
    expect(html).not.toContain("v3-greenlight-confirm");
  });

  it("a deleted conversation leaves its card, without a link", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightAllChanges
        changes={[scoped({ conversation: { id: "h9", exists: false, title: "", owner: null } })]}
        onOpen={() => undefined}
      />,
    );
    expect(html).toContain("The conversation was deleted");
    expect(html).not.toContain("v3-greenlight-view-x1");
    expect(html).toContain("v3-greenlight-change-x1");
  });

  it("says so when the gateway has no change yet", () => {
    expect(renderToStaticMarkup(<V3GreenlightAllChanges changes={[]} onOpen={() => undefined} />))
      .toContain("No change has been proposed on this gateway yet.");
  });
});

/** What a member who may only view must never be offered, whatever the page shows. */
const OPERATING = [
  "v3-greenlight-new", "v3-greenlight-input", "v3-greenlight-send", "v3-greenlight-confirm", "v3-greenlight-reject",
  "v3-greenlight-change-code", "v3-greenlight-code-input", "v3-greenlight-history-delete",
];
const offersNothing = (html: string) => {
  for (const id of OPERATING) expect(html).not.toContain(`data-testid="${id}`);
  expect(html).not.toContain("Q4WX7M");
  expect(html).not.toContain("<input");
  expect(html).not.toContain("<textarea");
};

describe("V3 Greenlight: members_read", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });
  const viewer = { enabled: true as const, read_only: true as const, refund_lab: false };
  const admin = { enabled: true as const, installed: true, model_id: "m", preview: PREVIEW, refund_lab: null };
  const theirs = { read_only: true, read_only_reason: "view_only" as const };

  it("a member's page is marked read-only and offers nothing to operate", () => {
    for (const html of [
      router(<V3GreenlightGate status={viewer} project="p" gatewayId="orders-gw-abcdefghij" />),
      router(<V3GreenlightGate status={{ ...viewer, refund_lab: true }} project="p" />),
    ]) {
      expect(html).toContain('data-testid="v3-greenlight-view-only"');
      expect(html).toContain("Choose a conversation from the history to read it.");
      expect(html).toContain("All changes on this gateway");
      expect(html).not.toContain("v3-greenlight-facts");
      offersNothing(html);
    }
    const pick = router(<V3GreenlightGate status={viewer} project="p" />);
    expect(pick).toContain('data-testid="v3-greenlight-pick-gateway"');
    expect(pick).toContain("choose View Greenlight");
  });

  it("the history has no Delete, also on a conversation the member started", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightHistory currentId={null} onOpen={() => undefined} onDelete={noop} history={{ resume: null, items: [
        entry({ id: "own", status: "awaiting", started_over: true, ...theirs }),
        entry({ id: "other", owned: false, owner: "ben", ...theirs })] }} />,
    );
    offersNothing(html);
    expect(html).toContain("Waiting for an administrator");
    expect(html.match(/v3-greenlight-history-reset/g)).toHaveLength(1);
  });

  it("a conversation reads with who asked, and says why there is no composer", () => {
    const html = renderToStaticMarkup(
      <V3GreenlightReadThread conversation={conversationOf({ ...theirs, owned: false, owner: "ben" })}
        rows={[{ role: "user", text: "cap refunds" }]} />,
    );
    expect(html).toContain(">ben<");
    expect(html).toContain('data-reason="view_only"');
    expect(html).toContain("Members can only view this conversation.");
    offersNothing(html);
  });

  it("a waiting change waits for an administrator, even if a code were sent", () => {
    for (const code of [undefined, "Q4WX7M"]) {
      const html = renderToStaticMarkup(<V3ChangeCard change={change({ code })} busy={null} error={null} viewOnly />);
      expect(html).toContain("Waiting for an administrator");
      expect(html).toContain("sh scripts/run agentcore.deploy apply");
      offersNothing(html);
    }
    const all = renderToStaticMarkup(<V3GreenlightAllChanges viewOnly onOpen={() => undefined} changes={[
      { ...change({ code: undefined }), conversation: { id: "v1", exists: true, title: "t", owner: "ben" } }]} />);
    expect(all).toContain("Waiting for an administrator");
    offersNothing(all);
  });

  it("an administrator is told that members can read, only while they can", () => {
    const page = (members_read: boolean) =>
      router(<V3GreenlightGate status={{ ...admin, admin_only: true, members_read }} project="p" gatewayId="gw" />);
    expect(page(true)).toContain('data-testid="v3-greenlight-members-read"');
    expect(page(false)).not.toContain("v3-greenlight-members-read");
  });
});
