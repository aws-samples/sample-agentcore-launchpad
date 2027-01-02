import { describe, expect, it } from "vitest";

import { localMcpPrograms, secretEnvNames, secretMcpNames } from "./command-risk";

describe("secrets and local programs in a form", () => {
  it("names what looks like a secret and leaves identifiers alone", () => {
    expect(secretEnvNames([
      { key: "CRM_API_KEY", value: "abc" }, { key: "LOG_LEVEL", value: "debug" }, { key: "SECRET_ARN", value: "arn:aws:x" },
      { key: "SETTING", value: "Bearer abcdefgh" }, { key: "DB", value: "postgres://u:p@h/d" }, { key: "API_KEY", value: "" },
    ])).toEqual(["CRM_API_KEY", "SETTING", "DB"]);
  });
  it("reads an MCP configuration, also a broken one", () => {
    const json = JSON.stringify({
      crm: { url: "https://x", headers: { Authorization: "abc", Accept: "json" } }, docs: { command: "uvx", env: { DOCS_TOKEN: "x" } },
    });
    expect(secretMcpNames(json)).toEqual(["crm: Authorization", "docs: DOCS_TOKEN"]);
    expect(localMcpPrograms(json)).toEqual(["docs"]);
    for (const bad of ["", "{", "[]", "null", "1"]) {
      expect(secretMcpNames(bad)).toEqual([]);
      expect(localMcpPrograms(bad)).toEqual([]);
    }
  });
});
