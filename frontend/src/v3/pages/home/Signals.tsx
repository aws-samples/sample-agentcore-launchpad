import { useTranslation } from "react-i18next";

import type { ObsDashboard, OnlineQuality, OverviewInfo, TtfaInfo } from "../../../lib/api";
import { scorePeriod } from "../../../v2/pages/home/common";
import { ms, pct } from "../../format";
import { Panel, Stat } from "../../ui";
import { fmtSpan, qualitySignal } from "./modules";
import { errorRateSignal, type Read } from "./todo";

/**
 * How the fleet is doing: agents running, and over 24 h the error rate, latency and online
 * quality. A card is red exactly when its number is on the list above (`readHome`). No
 * traffic is "no measurement", not 0 ms; a read that failed says so instead of "no traffic".
 */
export function Signals({
  live,
  total,
  traffic,
  quality,
}: {
  /** null until the agents were read */
  live: number | null;
  total: number;
  traffic: Read<ObsDashboard>;
  quality: Read<OnlineQuality>;
}) {
  const { t } = useTranslation();
  const tiles = traffic.data?.tiles;
  const measured = tiles !== undefined && tiles.traces.total > 0;
  const eSignal = errorRateSignal(traffic.data);
  const q = quality.data;
  const qSignal = qualitySignal(q?.mean);
  const foot = (text: string) =>
    measured ? text : traffic.data ? t("v3.home.noTraffic24h") : t(traffic.error ? "v3.home.unread" : "v3.home.reading");
  return (
    <div className="v3-grid c4" data-tour="stats" data-testid="v3-home-signals">
      <Panel signal={live ? "ok" : undefined}>
        <Stat label={t("v3.home.live")} value={live ?? "—"} signal={live ? "ok" : undefined}
          foot={live === null ? undefined : t("v3.home.ofTotal", { count: total })} />
      </Panel>
      <Panel signal={eSignal}>
        <Stat label={t("v3.home.errorRate")} value={measured ? pct(tiles.error_rate, 1) : "—"} signal={eSignal}
          foot={foot(t("v3.home.errorRateFoot", { total: tiles?.traces.total ?? 0, failed: tiles?.traces.error ?? 0 }))} />
      </Panel>
      <Panel>
        <Stat label={t("v3.home.p95")} value={measured ? ms(tiles.latency.p95_ms) : "—"} foot={foot(t("v3.home.p95Foot"))} />
      </Panel>
      <Panel signal={qSignal}>
        <Stat
          label={t("v2.home.kpi.quality")}
          value={q?.mean != null ? pct(q.mean) : "—"}
          signal={qSignal}
          foot={
            q === null
              ? t(quality.error ? "v3.home.unread" : "v3.home.reading")
              : q.configs === 0 && q.scores === 0
                ? t("overview.tiles.onlineQualityNone")
                : q.scores === 0
                  ? t("overview.tiles.onlineQualityPending")
                  : t("overview.tiles.onlineQualityFoot", { sessions: q.sessions, agents: q.agents })
          }
        />
      </Panel>
    </div>
  );
}

/** Background figures: registry assets, the average evaluation score and — administrators
 *  only — the workspace's median time to first agent. */
export function MoreSignals({ overview, ttfa, isAdmin }: { overview: OverviewInfo | null; ttfa: TtfaInfo | null; isAdmin: boolean }) {
  const { t, i18n } = useTranslation();
  const assets = overview?.registry_assets;
  const score = overview?.eval_score;
  return (
    <div className={isAdmin ? "v3-grid c3" : "v3-grid c2"} data-testid="v3-home-more-signals">
      <Panel>
        <Stat
          label={t("v2.home.kpi.assets")}
          value={assets ? assets.total : "—"}
          foot={assets ? t("overview.tiles.breakdown", { agents: assets.agents, tools: assets.tools, skills: assets.skills }) : undefined}
        />
      </Panel>
      <Panel>
        <Stat
          label={t("v2.home.kpi.avgScore")}
          value={score?.mean != null ? pct(score.mean) : "—"}
          foot={score
            ? score.mean != null ? t("v2.home.kpi.avgScoreSub", { period: scorePeriod(score, i18n.language), count: score.runs }) : t("overview.tiles.noRuns")
            : undefined}
        />
      </Panel>
      {isAdmin && (
        <Panel>
          <Stat
            label={t("v2.home.kpi.ttfa")}
            value={ttfa?.median_seconds != null ? fmtSpan(t, ttfa.median_seconds) : "—"}
            foot={ttfa ? (ttfa.samples > 0 ? t("v2.home.kpi.ttfaSub", { count: ttfa.samples }) : t("v2.home.kpi.ttfaNone")) : undefined}
          />
        </Panel>
      )}
    </div>
  );
}
