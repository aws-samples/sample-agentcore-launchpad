import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";

import { greenlightApi, type GreenlightStatus } from "../../../lib/api/greenlight";
import { greenlightPath } from "../../../lib/greenlight";
import { useProject } from "../../../workspace/project-context";
import { Button } from "../../ui";

/** The governance page's way into Greenlight for one gateway: shown only while the
 *  console has Greenlight on, and offered once the gateway is managed and has a policy
 *  engine (what the backend's gateway scope requires). To a member who may only view it
 *  says so, and it needs neither: the history is there whatever the gateway has now. */
export function GreenlightEntryButton({
  enabled,
  ready,
  viewOnly = false,
  onOpen,
}: {
  enabled: boolean;
  ready: boolean;
  viewOnly?: boolean;
  onOpen: () => void;
}) {
  const { t } = useTranslation();
  if (!enabled) return null;
  if (viewOnly) {
    return (
      <Button title={t("v2.governance.greenlightViewHint")} onClick={onOpen} testId="v2-governance-greenlight">
        {t("v2.governance.greenlightView")}
      </Button>
    );
  }
  return (
    <Button
      disabled={!ready}
      title={ready ? t("v2.governance.greenlightHint") : t("v2.greenlight.pickGateway")}
      onClick={onOpen}
      testId="v2-governance-greenlight"
    >
      {t("v2.governance.greenlight")}
    </Button>
  );
}

/** Greenlight is on here and this caller may use or view it (`admin_only`, `members_read`). */
export function offered(status: GreenlightStatus): boolean {
  return status.enabled && !status.restricted;
}

export function GreenlightEntry({ gatewayId, ready }: { gatewayId: string; ready: boolean }) {
  const navigate = useNavigate();
  const { current } = useProject();
  const project = current?.id ?? null;
  const [entry, setEntry] = useState<"none" | "open" | "view">("none");
  useEffect(() => {
    let live = true;
    // no AWS call: the status says whether the operator turned Greenlight on
    greenlightApi.status(project)
      .then((s) => { if (live) setEntry(!offered(s) ? "none" : s.read_only ? "view" : "open"); })
      .catch(() => { if (live) setEntry("none"); });
    return () => { live = false; };
  }, [project]);
  return (
    <GreenlightEntryButton enabled={entry !== "none"} ready={ready} viewOnly={entry === "view"}
      onOpen={() => navigate(greenlightPath(gatewayId))} />
  );
}
