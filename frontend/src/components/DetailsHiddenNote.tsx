import { useTranslation } from "react-i18next";

/**
 * Whom to ask, next to what the server cut short. `details_hidden` comes with every answer
 * that shows an agent's settings or a failed deploy to somebody who may not deploy the agent:
 * they get one sentence of an error, and `‹launchpad:hidden›` for the values set in its spec.
 * They start a canary with the code as it is (`candidateCode`): other code is a deploy.
 */
export function DetailsHiddenNote({
  of, about = "error",
}: {
  of: { details_hidden?: boolean } | null | undefined;
  about?: "error" | "values" | "candidateCode";
}) {
  const { t } = useTranslation();
  if (!of?.details_hidden) return null;
  return (
    <div data-testid="details-hidden" style={{ marginTop: 4, fontSize: 12.5 }}>
      {t(`detailsHidden.${about}`)}
    </div>
  );
}
