import { ArrowRight, Boxes, Code2, Download, Plug, SquareTerminal, Sparkles, Workflow } from "lucide-react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { useClaudeOnlyFeatures } from "../../../lib/model-defaults";
import { Panel } from "../../ui";

function WayCard({ to, icon, title, desc }: { to: string; icon: ReactNode; title: string; desc: string }) {
  return (
    <Link to={to} className="v3-way">
      <span className="icon" aria-hidden="true">{icon}</span>
      <span className="text">
        <b>{title}</b>
        <small>{desc}</small>
      </span>
      <ArrowRight size={14} className="go" aria-hidden="true" />
    </Link>
  );
}

/** The launch page's "Other ways to build" panel: every build route that is not the quick form. */
export function OtherWays() {
  const { t } = useTranslation();
  // the Claude Agent SDK route is a Claude-only feature (claude_only_features_enabled)
  const claudeOnly = useClaudeOnlyFeatures();
  return (
    <Panel title={t("v3.create.otherWays")}>
      <div style={{ display: "grid", gap: 8 }}>
        <WayCard to="/v2/agents?view=new&method=zip_runtime" icon={<Workflow size={16} />} title={t("v3.create.wayStrands")} desc={t("v3.create.wayStrandsSub")} />
        {claudeOnly && (
          <WayCard to="/v2/agents?view=new&method=container" icon={<Boxes size={16} />} title={t("v3.create.waySdk")} desc={t("v3.create.waySdkSub")} />
        )}
        <WayCard to="/v2/agents?view=new&method=byoc" icon={<Code2 size={16} />} title={t("v3.create.wayByoc")} desc={t("v3.create.wayByocSub")} />
        <WayCard to="/v2/agents?view=new&method=byoc&protocol=mcp" icon={<Plug size={16} />} title={t("v3.create.wayMcp")} desc={t("v3.create.wayMcpSub")} />
        <div style={{ height: 1, background: "var(--v3-line)", margin: "6px 0" }} aria-hidden="true" />
        <WayCard to="/v3/assistant" icon={<Sparkles size={16} />} title={t("v3.create.wayAssistant")} desc={t("v3.create.wayAssistantSub")} />
        <WayCard to="/v2/coding" icon={<SquareTerminal size={16} />} title={t("v3.create.wayIde")} desc={t("v3.create.wayIdeSub")} />
        <WayCard to="/agents/import" icon={<Download size={16} />} title={t("v3.create.wayImport")} desc={t("v3.create.wayImportSub")} />
      </div>
    </Panel>
  );
}
