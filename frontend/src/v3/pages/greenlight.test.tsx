import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../i18n";
import type { GreenlightChange, GreenlightPreview } from "../../lib/api/greenlight";
import { sortChanges } from "../../lib/greenlight";
import { hostedGroups, v3TwinOf } from "../nav";
import {
  V3ChangeCard,
  V3GreenlightChanges,
  V3GreenlightFacts,
  V3GreenlightGate,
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
