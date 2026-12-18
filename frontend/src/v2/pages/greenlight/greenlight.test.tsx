import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { GreenlightChange } from "../../../lib/api/greenlight";
import { GreenlightChanges, GreenlightFactsCard, GreenlightGate } from "../Greenlight";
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
const FACTS = {
  profile: "launchpad-greenlight", region: "us-east-1", account: "123456789012",
  gateway_id: "rw90-123456789012-refund-abcdefghij",
  gateway_arn: "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/rw90-123456789012-refund-abcdefghij",
  policy_engine_arn: "arn:aws:bedrock-agentcore:us-east-1:123456789012:policy-engine/eng",
  dashboard: "PolicyBuilder-rw90-123456789012-refund-abcdefghij",
  results_bucket: "launchpad-artifacts-123456789012-us-east-1",
  results_key_prefix: "greenlight/rw90-123456789012/", project_dir: "<project>",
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

  it("outside the lab, and before the preset is installed, says what is missing", () => {
    const off = renderToStaticMarkup(
      <GreenlightGate status={{ enabled: false }} project="proj-test" />,
    );
    expect(off).toContain('data-testid="greenlight-disabled"');
    expect(off).toContain("Refund lab project");
    const notInstalled = renderToStaticMarkup(
      <GreenlightGate status={{ enabled: true, installed: false, model_id: "m", facts: FACTS }} project="refund-lab" />,
    );
    expect(notInstalled).toContain('data-testid="greenlight-not-installed"');
    expect(notInstalled).toContain('href="/agents/new"');
  });

  it("the facts card names the lab's fixed resources", () => {
    const html = renderToStaticMarkup(
      <GreenlightFactsCard status={{ enabled: true, installed: true, model_id: "global.openai.gpt-6.1-sol", facts: FACTS }} />,
    );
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
