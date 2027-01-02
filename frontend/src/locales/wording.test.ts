/** The Chinese copy of V2 and V3 calls an agent 智能体 (GLOSSARY.md). Every string is checked, so a
 *  new page is covered as soon as it has copy; what is left out is listed here with its reason. */
import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import i18n from "../i18n";
import { V2_NAV } from "../v2/nav";
import zh from "./zh-CN/common.json";

/** Names that keep the English word. A new one goes here: what follows "Agent ", or what comes before " Agents". */
const AGENT_NAMES = "SDK|IDE|Context|Insights|Registry|OAuth|Development Lifecycle";
const NAMES_AGENTS = "Strands|Greenlight for";
const HOW_TO_NAME = "An agent is 智能体 in Chinese. A product name is added to AGENT_NAMES or NAMES_AGENTS in this file, one string to KEPT with its reason.";

/** "Agent" for an agent — not in such a name, a path, a package, an identifier or a permission key. */
const WORD = new RegExp(
  `(?<![\\w.@-])(?:(?<!/)|(?<=[\\u4e00-\\u9fff]/)|(?=A))(?!(?<=(?:${NAMES_AGENTS}) )Agents\\b)(?:[Aa]gents?|AGENTS?)` +
  `(?!\\w|\\.[a-z]| (?:${AGENT_NAMES})|-(?:to-|DLC))`,
);
const GAP = /智能体 [\u4e00-\u9fff]|[\u4e00-\u9fff] 智能体/;

/** Strings of V2 and V3 that keep the English word. */
const KEPT: Record<string, string> = {
  "glossary.name.agent": "the glossary entry gives both words, to look it up by",
  "v2.tasks.cw.notEvaluable": "quotes the error of AWS, “No evaluable agent spans found”",
};

/** Strings only a classic page (`src/pages/…`) shows: the classic console is not reworded. */
const CLASSIC: Record<string, string> = {
  Overview: "overview.tiles.deployedAgents overview.tiles.breakdownEmpty overview.feed.agent overview.feed.empty",
  CreateAgent: `
    agents.newAgent agents.breadcrumb agents.stats.total agents.empty.title agents.empty.cta
    create.kicker create.title create.permissionRequired create.launch create.launchPanel.agentResources create.republishConfirm.title
    create.methods.harness.desc create.methods.strands.desc create.methods.byoc.desc create.methods.byoc.spec3
    create.discovery.back create.discovery.reasons.not-agent-protocol create.discovery.reasons.harness-managed
    create.discovery.reasons.already-managed
    create.configure.name create.configure.protocolA2a create.configure.a2aSkills create.configure.memoryShortOffHint
    create.list.title create.list.empty create.list.deleted create.list.confirmDeleteTitle create.list.convertConfirmTitle
    create.list.convertConfirm create.list.convertedTitle create.list.searchPlaceholder create.list.noMatch`,
  "create/SystemPresetsPanel": `
    create.system.collision create.system.adminOptionsApiOnly create.system.presets.aws-agent-solution-architect.description
    create.system.settings.loopNote create.system.settings.configureHint create.system.settings.rowMissing`,
  Registry: `
    registry.consumer.meta registry.tabs.agents registry.drawer.useInNewAgent registry.drawer.agentCard registry.register.how.s4
    registry.a2aDemo.askTitle registry.a2aDemo.agent`,
  Chat: "chatPage.noAgents chatPage.memoryAgentDefined chatPage.emptyThread",
  Evaluation: `
    evalPage.runs.agent evalPage.newRun.sub evalPage.newRun.how.note evalPage.newRun.windowHint evalPage.newRun.cloudHint
    evalPage.newRun.actorModelHint`,
  EvaluationOnline: `
    evalPage.online.col.agent evalPage.online.matchedHint evalPage.online.formSub evalPage.online.form.agent
    evalPage.online.form.agentPick evalPage.online.form.agentHint evalPage.online.form.descriptionPlaceholder
    evalPage.online.form.disabledAgent evalPage.online.err.agent evalPage.online.kv.agent evalPage.online.duplicateWarn
    evalPage.online.externalReadonly evalPage.online.externalMatched evalPage.online.how.s1 evalPage.online.how.note
    evalPage.online.how.insightsNote`,
  EvaluationRuntimeCanary: "canaryPage.list.agent",
  Observability: `
    obs.tiles.agentsActive obs.traces.agentFilter obs.traces.agentAll obs.traces.empty obs.traces.cols.agent
    obs.sessions.empty obs.sessions.cols.agent obs.categories.agent`,
  Memory: "memoryPage.resources.agentCount memoryPage.resources.createSub",
  Users: "usersPage.permissionsHint usersPage.cols.permissions",
  CreateAgentAssistant: `
    assistantPage.backToCreate assistantNext.run.historyTitle assistantNext.ab.body assistantNext.ab.convert.confirmBody
    assistantNext.note`,
};
const classic = Object.values(CLASSIC).flatMap((keys) => keys.trim().split(/\s+/));

const copy = new Map<string, string>();
(function walk(node: object, at: string) {
  for (const [key, value] of Object.entries(node)) {
    if (typeof value === "string") copy.set(at + key, value.replace(/\{\{.*?\}\}/g, "{{}}"));
    else walk(value as object, `${at}${key}.`);
  }
})(zh, "");
const says = (pattern: RegExp, skip: string[] = []) =>
  [...copy].filter(([key, text]) => pattern.test(text) && !skip.includes(key)).map(([key, text]) => `${key}: ${text}`);

const SOURCES = import.meta.glob<string>(["../**/*.{ts,tsx}", "!**/*.test.*"], { query: "?raw", import: "default", eager: true });

/** The sources of V2 and V3, and everything they import (some of it lives beside the classic pages). */
function shown(): string[] {
  const seen = new Set<string>();
  const queue = Object.keys(SOURCES).filter((path) => /^\.\.\/(v2|v3|share|auth)\//.test(path));
  while (queue.length) {
    const path = queue.pop()!;
    if (seen.has(path)) continue;
    seen.add(path);
    for (const [, to] of SOURCES[path].matchAll(/(?:from|import)\s*\(?\s*["'](\.[^"']+)["']/g)) {
      const at = new URL(to, `http://x/a/${path.slice(3)}`).pathname.replace("/a/", "../");
      queue.push(...["", ".ts", ".tsx", "/index.ts", "/index.tsx"].map((end) => at + end).filter((file) => file in SOURCES));
    }
  }
  return [...seen];
}

describe("the Chinese copy of V2 and V3", () => {
  it("calls an agent 智能体", () => {
    expect(copy.size).toBeGreaterThan(15000);
    expect(copy.get("glossary.name.agent")).toBe("智能体（Agent）");
    expect(says(WORD, [...Object.keys(KEPT), ...classic]), HOW_TO_NAME).toEqual([]);
  });

  it("puts no space between 智能体 and Chinese", () => {
    expect(says(GAP)).toEqual([]);
  });

  it("is where the pages take the word from, not the source", () => {
    const own = shown().flatMap((file) => SOURCES[file].split("\n").flatMap((line, i) =>
      (/["'`>}]\s*Agents?\s*(?:["'`<]|\$?\{)/.test(line) && !/^\s*(\*|\/\/|\/\*)/.test(line) ? [`${file}:${i + 1}: ${line.trim()}`] : [])));
    expect(own).toEqual([]);
  });

  it("leaves out nothing that could be reworded, and nothing V2 or V3 shows", () => {
    const left = [...Object.keys(KEPT), ...classic];
    expect(left.filter((key) => !WORD.test(copy.get(key) ?? ""))).toEqual([]);
    expect(new Set(left).size).toBe(left.length);

    const files = shown();
    for (const file of ["../v2/V2Shell.tsx", "../v3/pages/Tasks.tsx", "../lib/errors.ts"]) expect(files).toContain(file);
    expect(files).not.toContain("../pages/CreateAgent.tsx");
    // a key is named whole, by the object it sits in, or by the start of a template: "a.b.c", "a.b", `a.b.${x}`
    const named = files.flatMap((file) =>
      [...SOURCES[file].matchAll(/["'`]([A-Za-z]\w*(?:\.[\w-]+)*\.?)(["'`]|\$\{)/g)]
        .filter(([, name]) => name.includes("."))
        .flatMap(([, name, end]) => classic
          .filter((key) => key === name || key.startsWith(name.endsWith(".") || end === "${" ? name : `${name}.`))
          .map((key) => `${file}: ${key}`)));
    expect(named).toEqual([]);
  });

  it("names a menu group the same where another page does", () => {
    const { categories, sections } = JSON.parse(readFileSync(new URL("../../../backend/app/data/video_sections.json", import.meta.url), "utf8")) as {
      categories: { id: string; title: Record<string, string> }[];
      sections: { id: string; title: Record<string, string> }[];
    };
    for (const lng of ["en", "zh-CN"]) {
      const t = i18n.getFixedT(lng);
      expect(categories.map(({ id, title }) => [id, title[lng]])).toEqual(V2_NAV.map((group) => [group.key, t(group.labelKey)]));
    }
    expect(sections.filter(({ title }) => WORD.test(title["zh-CN"]))).toEqual([]);
    expect(copy.get("v3.greenlight.eyebrow")).toBe(`${copy.get("v2.nav.groupRun")} · Greenlight`);
  });

  it("names the evaluation score in the tour as the home page does", () => {
    for (const lng of ["en", "zh-CN"]) {
      const t = i18n.getFixedT(lng);
      expect(t("v2.onboard.tour.statsBody").toLowerCase()).toContain(t("v2.home.kpi.avgScore").toLowerCase());
    }
  });

  it("tells an agent from a product name", () => {
    for (const bad of ["新建 Agent", "AGENT 名片", "子 Agent（内置）", "Claude Agent SDK Agent", "Strands Agent", "3 个 agents", "工具/Agent", "工具/agent", "MCP/Agent"]) expect(bad).toMatch(WORD);
    for (const good of [
      "Claude Agent SDK", "AgentCore Runtime", "AGENTCORE MEMORY", "Agent IDE", "Agent Context", "Agent-to-Agent 协议", "Agent-DLC", "Agent OAuth 客户端",
      "AWS Greenlight for Agents", "Strands Agents", ".claude/agents", "/v1/agents", "strands-agents-tools", "agentic", "AGENT_SKILLS", "agents.deploy 权限",
      "Agent Development Lifecycle",
    ]) expect(good).not.toMatch(WORD);
  });
});
