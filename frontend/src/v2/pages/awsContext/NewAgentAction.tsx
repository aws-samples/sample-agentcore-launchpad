import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import type { ContextGateway } from "../../../lib/api/awsContext";
import { Alert, Button } from "../../ui";
import { newAgentLink, newAgentState } from "./attach";

type Ctx = { id: string; name: string; status?: string | null };

/** "Create an agent with it" in the detail page's header: a link, or disabled with its reason. */
export function NewAgentAction({ ac, gateway }: { ac: Ctx; gateway: ContextGateway | null | undefined }) {
  const { t } = useTranslation();
  const state = newAgentState(gateway);
  if (ac.status !== "ACTIVE" || state === "hidden") return null;
  if (state === "needs_access") {
    return (
      <Button disabled title={t("v2.awsContext.detail.newAgentNeedsAccess")} testId="aws-context-new-agent-blocked">
        {t("v2.awsContext.detail.newAgent")}
      </Button>
    );
  }
  return (
    <Link className="v2-btn primary" to={newAgentLink({ id: ac.id, name: ac.name })} data-testid="aws-context-new-agent">
      {t("v2.awsContext.detail.newAgent")}
    </Link>
  );
}

/** What to do when the button is disabled: set Project access first. */
export function NewAgentHint({ ac, gateway }: { ac: Ctx; gateway: ContextGateway | null | undefined }) {
  const { t } = useTranslation();
  if (ac.status !== "ACTIVE" || newAgentState(gateway) !== "needs_access") return null;
  return (
    <Alert tone="info">
      <span data-testid="aws-context-new-agent-hint">{t("v2.awsContext.detail.newAgentNeedsAccess")}</span>
    </Alert>
  );
}
