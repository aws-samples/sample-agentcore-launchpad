import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import type { DeploymentInfo, JobInfo } from "../lib/api";
import { DetailsHiddenNote } from "./DetailsHiddenNote";
import { LaunchSequence } from "./LaunchSequence";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: { lang: "" } });
  await i18n.changeLanguage("en");
});

const job = (details_hidden?: boolean): JobInfo => ({
  id: "0123456789", type: "deploy", status: "failed", error: "no permission", events: [], details_hidden,
});
const deployment: DeploymentInfo = {
  id: "d", agent_id: "a", job_id: "j", status: "failed", started_at: null, ended_at: null,
  stages: [{ name: "deploy", status: "failed", detail: "no permission" }],
};
const launch = (details_hidden?: boolean) =>
  renderToStaticMarkup(
    <LaunchSequence deployment={deployment} job={job(details_hidden)} agentStatus="failed" detailsMode onRestart={() => {}} />,
  );

describe("DetailsHiddenNote", () => {
  it("says whom to ask only when the server cut the answer short", () => {
    expect(renderToStaticMarkup(<DetailsHiddenNote of={{ details_hidden: true }} />)).toContain("who can deploy this agent");
    for (const of of [null, undefined, {}, { details_hidden: false }])
      expect(renderToStaticMarkup(<DetailsHiddenNote of={of} />)).toBe("");
  });

  it("stands beside the short reason of a failed deploy", () => {
    expect(launch(true)).toContain("details-hidden");
    expect(launch(true)).toContain("no permission");
    expect(launch(false)).not.toContain("details-hidden");
    expect(launch()).not.toContain("details-hidden");
  });

  it("names the values when it is about those, in both languages", async () => {
    const values = <DetailsHiddenNote of={{ details_hidden: true }} about="values" />;
    expect(renderToStaticMarkup(values)).toContain("environment variables");
    await i18n.changeLanguage("zh-CN");
    expect(renderToStaticMarkup(values)).toContain("环境变量");
    expect(renderToStaticMarkup(<DetailsHiddenNote of={{ details_hidden: true }} />)).toContain("有部署权限的人");
    await i18n.changeLanguage("en");
  });
});
