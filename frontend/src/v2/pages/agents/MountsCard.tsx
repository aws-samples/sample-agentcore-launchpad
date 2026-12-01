import { useTranslation } from "react-i18next";

import { type AgentStorage, storageApi } from "../../../lib/api/storage";
import type { MountRoute } from "../../../lib/storage-mounts";
import { useLoad } from "../../hooks";
import { Card, Table, Tag } from "../../ui";

export interface NfsMountRow {
  path: string;
  storage: string;
  mode: string;
  route: MountRoute;
}

/** The agent's S3 Files / EFS mounts (catalog and inline), each with the route it takes —
 *  a VPC mount through mount targets, or an endpoint mount through the regional endpoint
 *  (GLOSSARY). S3 bucket mounts and session storage ride neither, so they are left out. */
export function nfsMountRows(data: AgentStorage | null | undefined, inlineLabel: string): NfsMountRow[] {
  if (!data?.nfs_route) return [];
  const route = data.nfs_route;
  return [
    ...data.mounts
      .filter((m) => m.entry && m.entry.kind !== "s3bucket")
      .map((m) => ({ path: m.mount_path, storage: `${m.entry?.name ?? m.storage_id} · ${m.entry?.kind === "efs" ? "EFS" : "S3 Files"}`, mode: m.mode, route })),
    ...data.inline
      .filter((m) => m.kind !== "s3bucket")
      .map((m) => ({ path: m.mount_path ?? "—", storage: `${m.kind === "efs" ? "EFS" : "S3 Files"} · ${inlineLabel}`, mode: m.mode, route })),
  ];
}

/** Agent detail: how each S3 Files / EFS mount is reached. Hidden when there are none. */
export function MountsCard({ agentId }: { agentId: string }) {
  const { t } = useTranslation();
  const { data } = useLoad<AgentStorage>(() => storageApi.forAgent(agentId), `v2-agent-mounts:${agentId}`);
  const rows = nfsMountRows(data, t("storage.mount.route.inline"));
  if (rows.length === 0) return null;
  return (
    <Card title={t("storage.mount.route.cardTitle")} testId="v2-agent-mounts">
      <Table<NfsMountRow>
        columns={[
          { key: "p", title: t("storage.mount.route.colPath"), render: (r) => <span className="mono">{r.path}</span> },
          { key: "s", title: t("storage.mount.route.colStorage"), render: (r) => r.storage },
          { key: "m", title: t("storage.mount.route.colMode"), render: (r) => <span className="mono">{r.mode}</span> },
          {
            key: "r",
            title: t("storage.mount.route.label"),
            render: (r) => (
              <span title={t(r.route === "endpoint" ? "storage.mount.route.endpointHint" : "storage.mount.route.vpcHint")}>
                <Tag tone={r.route === "endpoint" ? "blue" : "gray"}>{t(`storage.mount.route.${r.route}`)}</Tag>
              </span>
            ),
          },
        ]}
        rows={rows}
        rowKey={(r) => r.path}
        density="dense"
      />
    </Card>
  );
}
