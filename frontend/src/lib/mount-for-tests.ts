import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { vi } from "vitest";

/**
 * Mounts a tree for real, effects included, without a DOM library: stand-ins for the few
 * node calls React makes. Enough to read the page's text; there are no events or layout.
 */
class Node {
  childNodes: Node[] = [];
  style = {};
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
  setAttribute() {}
  removeAttribute() {}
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
  };
}
