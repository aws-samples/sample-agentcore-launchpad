import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { vi } from "vitest";

/** Where elements are, for a test about places: set `rect`. */
export const layout: { rect: (node: { contains(other: unknown): boolean }) => Partial<DOMRect> } = { rect: () => ({}) };

/**
 * Mounts a tree for real, effects included, without a DOM library: stand-ins for the few
 * node calls React makes. Enough to read the page's text. There are no events or layout, but
 * a test can call an element's own handlers (`props`), and give elements a place (`rect`).
 */
class Node {
  childNodes: Node[] = [];
  style = { setProperty: () => undefined };
  private own = "";
  constructor(readonly nodeType: number, readonly nodeName: string, readonly ownerDocument: unknown) {}
  readonly namespaceURI = "http://www.w3.org/1999/xhtml";
  get tagName() { return this.nodeName; }
  get textContent(): string { return this.own + this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(text: string) { this.own = text; this.childNodes = []; }
  set nodeValue(text: string) { this.own = text; }
  appendChild(node: Node) { this.removeChild(node); this.childNodes.push(node); }
  insertBefore(node: Node, before: Node) {
    this.removeChild(node);
    this.childNodes.splice(this.childNodes.indexOf(before), 0, node);
  }
  removeChild(node: Node) { this.childNodes = this.childNodes.filter((n) => n !== node); }
  private attributes: Record<string, string> = {};
  setAttribute(name: string, value: unknown) { this.attributes[name] = String(value); }
  removeAttribute(name: string) { delete this.attributes[name]; }
  /** Only `[attribute="value"]`. */
  querySelectorAll(selector: string): Node[] {
    const [, name, value] = /^\[([\w-]+)="(.*)"\]$/.exec(selector) ?? [];
    return this.childNodes.flatMap((n) => [...(name && n.attributes[name] === value ? [n] : []), ...n.querySelectorAll(selector)]);
  }
  querySelector(selector: string) { return this.querySelectorAll(selector)[0] ?? null; }
  contains(node: unknown): boolean { return node === this || this.childNodes.some((n) => n.contains(node)); }
  focus() { (this.ownerDocument as { activeElement: unknown }).activeElement = this; }
  offsetHeight = 0;
  /** of a <select>: React marks the chosen one */
  options: Node[] = [];
  getBoundingClientRect() { return { top: 0, bottom: 0, left: 0, right: 0, ...layout.rect(this) }; }
  addEventListener() {}
  removeEventListener() {}
}

/** The globals React and the pages look for; call it before the first mount. */
export function stubDom(): void {
  const listen = { addEventListener: () => undefined, removeEventListener: () => undefined };
  const document: Record<string, unknown> = { ...listen, nodeType: 9, activeElement: null, documentElement: {} };
  document.createElement = (name: string) => new Node(1, name.toUpperCase(), document);
  document.createElementNS = (_ns: string, name: string) => new Node(1, name, document);
  document.createTextNode = (text: string) => Object.assign(new Node(3, "#text", document), { nodeValue: text });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("document", document);
  vi.stubGlobal("window", { ...listen, document, event: undefined, HTMLIFrameElement: class {} });
}

export function mount() {
  const at = new Node(1, "DIV", globalThis.document);
  const root = createRoot(at as unknown as Element);
  return {
    render: (tree: ReactNode) => act(async () => root.render(tree)),
    unmount: () => act(async () => root.unmount()),
    text: () => at.textContent,
    /** the element with this data-testid, or all with this attribute; null / [] without */
    find: (testId: string) => at.querySelector(`[data-testid="${testId}"]`),
    all: (attribute: string, value: string) => at.querySelectorAll(`[${attribute}="${value}"]`),
    /** what React gave that element: its handlers and attributes */
    props: (testId: string): Record<string, unknown> | undefined => {
      const node = at.querySelector(`[data-testid="${testId}"]`);
      const key = node && Object.keys(node).find((k) => k.startsWith("__reactProps$"));
      return key ? (node as unknown as Record<string, Record<string, unknown>>)[key] : undefined;
    },
  };
}
