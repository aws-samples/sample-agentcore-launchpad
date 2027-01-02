import { describe, expect, it } from "vitest";

import { draggedFiles, pastedFiles } from "./files";

/** The parts of a DataTransfer the page looks at. */
const data = (text: string, ...names: string[]) =>
  ({
    types: [...(text ? ["text/plain"] : []), ...(names.length ? ["Files"] : [])],
    files: names.map((name) => ({ name })),
    getData: (type: string) => (type === "text/plain" ? text : ""),
  }) as unknown as DataTransfer;

describe("files on the share page, which takes text only", () => {
  it("a pasted picture or file is one", () => {
    expect(pastedFiles(data("", "image.png"))).toBe(true);
    expect(pastedFiles(data("", "a.pdf", "b.pdf"))).toBe(true);
  });

  it("so is a copied file that brings its own name or path as text", () => {
    expect(pastedFiles(data("report.pdf", "report.pdf"))).toBe(true);
    expect(pastedFiles(data("/home/me/a.pdf\r\nfile:///home/me/b%20c.pdf", "a.pdf", "b c.pdf"))).toBe(true);
  });

  it("text from Word or Excel, which comes with a picture of itself, is text", () => {
    expect(pastedFiles(data("Q1\t120", "image.png"))).toBe(false);
    expect(pastedFiles(data("plain words"))).toBe(false);
    expect(pastedFiles(null)).toBe(false);
  });

  it("dragged files are told from dragged text", () => {
    expect(draggedFiles(data("", "a.png"))).toBe(true);
    expect(draggedFiles(data("some words"))).toBe(false);
    expect(draggedFiles(null)).toBe(false);
  });
});
