import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { GreenlightChange } from "../../../lib/api/greenlight";
import type { GreenlightPreview } from "../../../lib/api/greenlight";
import { sortChanges } from "../../../lib/greenlight";
import { GreenlightChanges, GreenlightFactsCard, GreenlightGate, PreviewNotice } from "../Greenlight";
import { ChangeCard } from "./ChangeCard";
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
