import { useTranslation } from "react-i18next";

import type { ConsoleUser } from "../../../lib/api";
import { renewsAtSignIn } from "../../../v2/pages/users/common";

/** Expiry + days left; a pending account's window only starts on approval. */
export function V3Validity({ user }: { user: ConsoleUser }) {
  const { t } = useTranslation();
  if (!user.expires_at) {
    return <span className="v3-usr-muted">{t(user.state === "pending" ? "usersPage.startsOnApproval" : "usersPage.neverExpires")}</span>;
  }
  const soon = user.state === "active" && (user.days_remaining ?? 0) <= 3;
  return (
    <span className={soon ? "v3-usr-soon" : undefined}>
      {t("usersPage.daysRemaining", { count: user.days_remaining ?? 0 })}
      <small className="v3-usr-muted"> · {user.expires_at.slice(0, 10)}</small>
      {renewsAtSignIn(user) && <small className="v3-usr-muted v3-usr-renews">{t("v2.users.ssoRenews")}</small>}
    </span>
  );
}
