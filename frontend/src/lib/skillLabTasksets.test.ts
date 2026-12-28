import type { TFunction } from "i18next";
import { describe, expect, it } from "vitest";

import { emptyDraft, mirrorTaskErrors, toDraft } from "./skillLabTasksets";

const t = ((key: string) => key) as unknown as TFunction;
const task = (id: string) => ({ id, question: "q", rubric: "r" });
const problem = (draft: ReturnType<typeof toDraft>) =>
  mirrorTaskErrors({ tasks: [draft] }, t).tasks[draft.key];

describe("task ids", () => {
  it.each(["task_001", "v1.2-b", "登录_1", "9"])("accepts %s", (id) => {
    expect(problem({ ...emptyDraft(1), id, question: "q", rubric: "r" })).toBeUndefined();
  });

  it.each([".", "..", "a/b", "a\\b", "a..b", ".hidden", "-x", "case 1"])("refuses %s", (id) => {
    expect(problem({ ...emptyDraft(1), id, question: "q", rubric: "r" })).toBe(
      "skillLab.tasksets.err.idUnsafe",
    );
  });

  it("keeps an id the task set already has, unless it cannot name a directory", () => {
    expect(problem(toDraft(task("case 1")))).toBeUndefined();
    expect(problem({ ...toDraft(task("case 1")), id: "case 2" })).toBeDefined();
    expect(problem(toDraft(task(".")))).toBeDefined();
  });
});
