import { AGENT_CONTEXT_ID_RE } from "../../../lib/api/awsContext";
import type { Signal } from "../../signals";

/**
 * `/v2/aws-context` sub-pages are `?view=` states (the V2 convention): the list (no
 * `view`), `view=detail&id=<agent context id>` and `view=playground[&id=]`. Kept free
 * of React so the routing and the status signals are unit-testable.
 */

export type AwsContextView =
  | { view: "list" }
  | { view: "detail"; id: string }
  | { view: "playground"; id: string | null };

const isId = (value: string | null): value is string =>
  !!value && value.length <= 180 && AGENT_CONTEXT_ID_RE.test(value);

/** The view a URL asks for. A malformed id never reaches the backend: a detail
 *  view without one lands on the list, a playground without one picks none. */
export function awsContextView(params: URLSearchParams): AwsContextView {
  const view = params.get("view");
  const id = params.get("id");
  if (view === "detail") return isId(id) ? { view: "detail", id } : { view: "list" };
  if (view === "playground") return { view: "playground", id: isId(id) ? id : null };
  return { view: "list" };
}

/** The search params of a view (defaults omitted, so URLs stay short). */
export function viewSearch(view: AwsContextView): Record<string, string> {
  if (view.view === "detail") return { view: "detail", id: view.id };
  if (view.view === "playground") return view.id ? { view: "playground", id: view.id } : { view: "playground" };
  return {};
}

/** An Agent Context's or a connection's status as a lamp. */
export function statusSignal(status: string | null | undefined): Signal {
  switch (status) {
    case "ACTIVE":
      return "ok";
    case "CREATING":
    case "UPDATING":
      return "wait";
    case "FAILED":
    case "DELETING":
      return "act";
    default:
      return "off";
  }
}

/** A step's status as a lamp (the playground trace). */
export function stepSignal(status: string | null | undefined): Signal {
  if (status === "SUCCEEDED") return "ok";
  if (status === "FAILED") return "act";
  if (status === "IN_PROGRESS") return "wait";
  return "off";
}

/** The i18n key of a connection's source type (unknown types show raw). */
export function connectionTypeKey(type: string | null | undefined): string | null {
  switch (type) {
    case "GLUE_DATA_CATALOG":
      return "v2.awsContext.type.glue";
    case "BEDROCK_KNOWLEDGE_BASE":
      return "v2.awsContext.type.kb";
    case "DATABRICKS":
      return "v2.awsContext.type.databricks";
    case "SNOWFLAKE":
      return "v2.awsContext.type.snowflake";
    default:
      return null;
  }
}
