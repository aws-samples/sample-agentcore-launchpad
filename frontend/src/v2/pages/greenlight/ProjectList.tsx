import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { greenlightApi } from "../../../lib/api/greenlight";
import { conversationPath } from "../../../lib/greenlight";
import { useLoad } from "../../hooks";
import { Alert, Button, Card, Spin } from "../../ui";
import { HistoryEntry } from "./History";

/**
 * The page without a gateway: the current project's conversations on every gateway, most
 * recently active first, read from the console's own ledger. An entry opens its gateway's
 * page at that conversation.
 */
export function GreenlightProjectList({ project }: { project: string | null }) {
  const { t } = useTranslation();
  const list = useLoad(() => greenlightApi.projectHistory(project), `greenlight-project:${project}`);
  const items = list.data?.items ?? [];
  return (
    <Card title={t("v2.greenlight.projectList.title")} sub={t("v2.greenlight.projectList.sub")}
      testId="greenlight-project-card">
      {list.error ? (
        <Alert tone="error" action={<Button size="sm" onClick={list.reload}>{t("v2.common.retry")}</Button>}>
          <span data-testid="greenlight-project-error">{list.error}</span>
        </Alert>
      ) : !list.data ? (
        <Spin />
      ) : items.length === 0 ? (
        <div className="v2-muted" data-testid="greenlight-project-empty">{t("v2.greenlight.projectList.empty")}</div>
      ) : (
        <>
          <ul className="v2-greenlight-history whole" data-testid="greenlight-project-list">
            {items.map((item) => (
              <li key={item.id}>
                <Link className="entry" to={conversationPath("/v2/greenlight", item)}
                  data-testid={`greenlight-project-${item.id}`}>
                  <HistoryEntry item={item} gateway />
                </Link>
              </li>
            ))}
          </ul>
          {list.data.capped && (
            <p className="v2-muted" data-testid="greenlight-project-capped">
              {t("v2.greenlight.projectList.capped", { n: items.length })}
            </p>
          )}
        </>
      )}
    </Card>
  );
}
