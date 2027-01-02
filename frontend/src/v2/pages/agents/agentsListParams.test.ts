import { describe, expect, it } from "vitest";

import {
  LIST_DEFAULTS,
  listOnly,
  nextSort,
  parseListParams,
  sortAgents,
  sortState,
  withView,
  writeListParams,
} from "./agentsListParams";

const p = (s: string) => new URLSearchParams(s);

describe("parseListParams", () => {
  it("is all defaults on an empty query", () => {
    expect(parseListParams(p(""))).toEqual(LIST_DEFAULTS);
  });

  it("reads q, status and method", () => {
    expect(parseListParams(p("q=hr%20bot&status=failed&method=harness"))).toEqual({
      q: "hr bot",
      status: "failed",
      method: "harness",
      sort: "",
    });
  });

  it("ignores unknown status and method values", () => {
    expect(parseListParams(p("status=broken&method=lambda&q=x"))).toEqual({
      q: "x",
      status: "",
      method: "",
      sort: "",
    });
  });

  it("keeps the search text exactly as typed", () => {
    expect(parseListParams(p("q=%20a%20")).q).toBe(" a ");
  });

  it("does not treat view/id as filters", () => {
    expect(parseListParams(p("view=detail&id=a1"))).toEqual(LIST_DEFAULTS);
  });
});

describe("writeListParams", () => {
  it("omits defaults", () => {
    expect(writeListParams(p(""), LIST_DEFAULTS).toString()).toBe("");
  });

  it("removes a filter set back to all", () => {
    const next = writeListParams(p("status=active&method=byoc&q=x"), { ...LIST_DEFAULTS, q: "x" });
    expect(next.toString()).toBe("q=x");
  });

  it("keeps other params untouched", () => {
    const next = writeListParams(p("view=detail&id=a1"), { ...LIST_DEFAULTS, status: "active" });
    expect(next.get("view")).toBe("detail");
    expect(next.get("id")).toBe("a1");
    expect(next.get("status")).toBe("active");
  });

  it("does not mutate its input", () => {
    const prev = p("status=active");
    writeListParams(prev, LIST_DEFAULTS);
    expect(prev.toString()).toBe("status=active");
  });

  it("round-trips through parse", () => {
    const f = { q: "a&b=c", status: "deploying", method: "zip_runtime", sort: "-name" } as const;
    expect(parseListParams(writeListParams(p(""), f))).toEqual(f);
  });
});

describe("listOnly / withView", () => {
  it("listOnly drops view, id and invalid filters", () => {
    expect(listOnly(p("view=detail&id=a1&status=failed&method=nope&x=1")).toString()).toBe(
      "status=failed",
    );
  });

  it("withView sets the sub-view and carries the filters", () => {
    const next = withView(p("view=detail&id=old&q=hr&method=harness"), "identity", "a2");
    expect(next.get("view")).toBe("identity");
    expect(next.get("id")).toBe("a2");
    expect(parseListParams(next)).toEqual({ q: "hr", status: "", method: "harness", sort: "" });
    expect(listOnly(next).toString()).toBe("q=hr&method=harness");
  });

  it("withView on a bare list is just view + id", () => {
    expect(withView(p(""), "detail", "a1").toString()).toBe("view=detail&id=a1");
  });
});

describe("sorting", () => {
  const row = (id: string, name: string, updated_at: string | null, display_name?: string) =>
    ({ id, name, updated_at, display_name }) as Parameters<typeof sortAgents>[0][number];
  const rows = [
    row("a", "beta", "2026-07-10T00:00:00"),
    row("b", "alpha-10", "2026-07-15T00:00:00"),
    row("c", "zzz", "2026-07-09T00:00:00", "Alpha-2"),
    row("d", "gamma", null),
  ];
  const ids = (sort: Parameters<typeof sortAgents>[1]) => sortAgents(rows, sort, "en").map((a) => a.id).join("");

  it("defaults to the time the list shows, newest first, and keeps that out of the URL", () => {
    expect(sortState("")).toEqual({ key: "updated", dir: "desc" });
    expect(ids("")).toBe("bacd");
    expect(writeListParams(p(""), { ...LIST_DEFAULTS, sort: "" }).toString()).toBe("");
  });

  it("sorts by the name on screen, numbers as numbers", () => {
    expect(ids("name")).toBe("cbad");
    expect(ids("-name")).toBe("dabc");
  });

  it("sorts oldest first, an agent without a time still last", () => {
    expect(ids("updated")).toBe("cabd");
  });

  it("a header click sorts by that column, a second one turns it around", () => {
    expect(nextSort("", "name")).toBe("name");
    expect(nextSort("name", "name")).toBe("-name");
    expect(nextSort("-name", "name")).toBe("name");
    expect(nextSort("-name", "updated")).toBe("");
    expect(nextSort("", "updated")).toBe("updated");
    expect(nextSort("updated", "updated")).toBe("");
  });

  it("is a URL param that an unknown value leaves at the default, and a detail round-trip keeps", () => {
    expect(parseListParams(p("sort=-name")).sort).toBe("-name");
    expect(parseListParams(p("sort=owner")).sort).toBe("");
    expect(listOnly(withView(p("sort=name&q=x"), "detail", "a")).toString()).toBe("q=x&sort=name");
  });
});
