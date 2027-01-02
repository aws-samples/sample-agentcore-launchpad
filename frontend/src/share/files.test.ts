import { describe, expect, it } from "vitest";

import { pastedFiles, watchFiles } from "./files";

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

  /** What the page does with one event: [the browser is kept from acting, the person is told]. */
  const on = (type: string, carried: Record<string, unknown>) => {
    const page = new EventTarget();
    let told = 0;
    const stop = watchFiles(page as Window, () => told++);
    const event = Object.assign(new Event(type, { cancelable: true }), carried);
    page.dispatchEvent(event);
    stop();
    page.dispatchEvent(Object.assign(new Event(type, { cancelable: true }), carried));
    return [event.defaultPrevented, told];
  };

  it("a file that is let go on the page does not open and is answered", () => {
    expect(on("drop", { dataTransfer: data("", "a.png") })).toEqual([true, 1]);
    expect(on("paste", { clipboardData: data("", "a.png") })).toEqual([true, 1]);
  });

  it("one that only passes over it is not", () => {
    expect(on("dragover", { dataTransfer: data("", "a.png") })).toEqual([true, 0]);
  });

  it("text is left to the browser", () => {
    for (const type of ["dragover", "drop"]) expect(on(type, { dataTransfer: data("some words") })).toEqual([false, 0]);
    expect(on("paste", { clipboardData: data("some words") })).toEqual([false, 0]);
    expect(on("drop", { dataTransfer: null })).toEqual([false, 0]);
  });
});
