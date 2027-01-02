import { ArrowRight, RefreshCw } from "lucide-react";
import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { useAuth } from "../../auth/auth-context";
import { api, type AnnouncementPage, dlcApi, type InboxInfo, type PublicAnnouncement, type TtfaInfo } from "../../lib/api";
import { loadTasks } from "../../v2/tasks";
import { useWorkspace } from "../../workspace/workspace-context";
import { useHiddenNav } from "../hiddenNav";
import { HOME_SECTIONS } from "../nav";
import { LaunchSequence } from "../onboarding/LaunchSequence";
import { YourTurn } from "../story/YourTurn";
import { agentSignal } from "../signals";
import { Chip, Empty, Lamp, Notice, PageHead, Panel, Skeleton, Spark, Stat } from "../ui";
import { useLoad } from "../hooks";
import { ago } from "../format";
import { useProject } from "../../workspace/project-context";
import { AnnouncementsBrief } from "./home/AnnouncementsBrief";
import "./home/home.css";
import { Lifecycle } from "./home/Lifecycle";
import { HomeNotes } from "./home/HomeNotes";
import { RecentTasks } from "./home/RecentTasks";
import { type ReleaseSnapshot, readReleases } from "./home/releases";
import { ServiceHealthPanel } from "./home/ServiceHealthPanel";
import { MoreSignals, Signals } from "./home/Signals";
import { headline, readHome, sourceNames } from "./home/todo";
import { TodoPanel } from "./home/TodoPanel";

/** What the page holds instead of release states while it runs without the gate. */
const NO_RELEASES: ReleaseSnapshot = { states: {}, unavailable: 0, unchecked: 0 };

/**
 * The workbench. Its first question is not "how is everything" but "what needs me": the
 * headline answers it, the list right under it holds exactly the things the headline
 * counted, most urgent first (`readHome`), and one quiet strip carries what is under way
 * or only worth knowing. The platform's notices are one line. Then the numbers, the fleet
 * with its traffic, and the recent evaluation tasks. The Agent lifecycle and the services'
 * setup show only while the workspace has no agent. Menu settings may hide the launch
 * sequence and "Next steps" for everyone (`HOME_SECTIONS`).
 */
export function V3Home() {
  const { t } = useTranslation();
  const { current } = useWorkspace();
  const ws = current?.id ?? "";
  const project = useProject();
  const agents = useLoad(() => api.listAgents(), `v3-home-agents:${ws}`);
  const list = useMemo(() => (agents.data?.agents ?? []).filter((a) => a.status !== "deleted"), [agents.data]);
  const releaseKey = list.map((a) => `${a.id}:${a.status}:${a.version}:${a.updated_at}`).join(",");
  const { isAdmin } = useAuth();
  const { hidden, ready: hiddenReady } = useHiddenNav();
  // Menu settings hid 放行门: the console runs without the release gate, so the page
  // reads no release states and speaks only of deploys (no gate wording, no coverage
  // warning, no release column). Decided once the hidden list has answered.
  const gateless = hiddenReady && hidden.has("/v3/gate");
  const rel = useLoad(
    () => (!hiddenReady || gateless ? Promise.resolve(NO_RELEASES) : readReleases(list, (id) => dlcApi.release(id))),
    `v3-home-rel:${ws}:${releaseKey}:${hiddenReady}:${gateless}`);
  const dash = useLoad(() => api.obsDashboard("24h"), `v3-home-dash:${ws}`);
  const showLaunch = hiddenReady && !hidden.has(HOME_SECTIONS.launch);
  const showTurn = hiddenReady && !hidden.has(HOME_SECTIONS.turn);
  const overview = useLoad(() => api.getOverview(), `v3-home-overview:${ws}`);
  const quality = useLoad(() => api.overviewOnlineQuality(), `v3-home-quality:${ws}`);
  // administrator-only reads; a member (or a 403 / older backend) simply gets no tile or inbox
  const ttfa = useLoad<TtfaInfo | null>(
    () => (isAdmin ? api.overviewTtfa() : Promise.resolve(null)), `v3-home-ttfa:${ws}:${isAdmin}`);
  const inbox = useLoad<InboxInfo | null>(
    () => (isAdmin ? api.inbox() : Promise.resolve(null)), `v3-home-inbox:${ws}:${isAdmin}`);
  const tasks = useLoad(loadTasks, `v3-home-tasks:${ws}`);
  // hub-global notices; a failed read just leaves the board out
  const notices = useLoad<AnnouncementPage<PublicAnnouncement>>(() => api.listAnnouncements(5, 0), "v3-home-announcements");

  const home = readHome({
    agents: { ...agents, data: agents.data && list },
    // held until the menu answered whether the page runs with the gate
    releases: gateless ? null : hiddenReady && agents.data ? rel : { data: null, error: null, loading: true },
    traffic: dash,
    quality,
    inbox: isAdmin ? inbox : null,
    projectId: project.current?.id,
    readOnly: project.current != null && project.current.status !== "active",
  });
  const live = list.filter((a) => a.status === "active").length;
  const tiles = dash.data?.tiles;
  const hasTraffic = Boolean(tiles && tiles.traces.total > 0);
  const series = dash.data?.series ?? [];
  const noAgents = agents.data !== null && list.length === 0;
  const refresh = () => {
    agents.reload(); rel.reload(); dash.reload();
    overview.reload(); quality.reload(); ttfa.reload(); inbox.reload(); tasks.reload(); notices.reload();
  };

  return (
    <div className="v3-reveal v3-home">
      <PageHead
        eyebrow={t("v3.home.eyebrow", { ws: current ? `${current.name} · ${current.region}` : "—" })}
        title={headline(t, home)}
        // with nothing to handle, the line below says what was checked
        sub={home.count > 0 || home.missing.length > 0 ? t("v3.home.sub", { list: sourceNames(t, home.checked) }) : undefined}
        end={<><button type="button" className="v3-btn" onClick={refresh} disabled={agents.loading || rel.loading || dash.loading}>
          <RefreshCw size={14} /> {t("v3.ux.refresh")}
        </button><Link to="/v3/create" className="v3-btn primary">{t("v3.nav.create")}</Link></>}
      />
      <div className="v3-home-lead" data-tour="queue">
        <TodoPanel home={home} onRetry={refresh} />
        <HomeNotes home={home} />
      </div>
      <AnnouncementsBrief page={notices.data} isAdmin={isAdmin} />

      <Signals live={agents.data ? live : null} total={list.length} traffic={dash} quality={quality} />
      <MoreSignals overview={overview.data} ttfa={ttfa.data} isAdmin={isAdmin} />

      {agents.data && showLaunch && (
        <LaunchSequence workspace={current ?? null} agents={list} releases={rel.data?.states ?? null} />
      )}
      {/* the storyline's suggestions: what could come next, in no count (storyline-ux §3.4) */}
      {list.length > 0 && showTurn && <YourTurn refresh={releaseKey} />}

      <div className="v3-grid v3-split v3-home-fleet">
        <Panel
          title={t("v3.home.fleet")}
          end={<Link to="/v3/agents" className="v3-btn ghost sm">{t("v3.home.allAgents")} <ArrowRight size={13} /></Link>}
          flush
        >
          {!agents.data ? (
            <div style={{ padding: 20 }}>
              {agents.error ? <Notice s="act">{t("v3.ux.agentsFailed")} {agents.error}</Notice> : <Skeleton rows={5} />}
            </div>
          ) : list.length === 0 ? (
            <Empty title={t("v3.home.noAgents")}>
              <Link to="/v3/create" className="v3-btn primary">{t("v3.nav.create")}</Link>
            </Empty>
          ) : (
            <table className="v3-table">
              <thead>
                <tr>
                  <th />
                  <th>{t("v3.agents.name")}</th>
                  <th>{t("v3.agents.method")}</th>
                  <th className="num">{t("v3.agents.version")}</th>
                  {!gateless && <th>{t("v3.agents.release")}</th>}
                  <th className="num">{t("v3.agents.updated")}</th>
                </tr>
              </thead>
              <tbody>
                {list.slice(0, 8).map((a) => {
                  const state = rel.data?.states[a.id]?.state;
                  return (
                    <tr key={a.id}>
                      <td style={{ width: 30 }}><Lamp s={agentSignal(a)} live={a.status === "active"} /></td>
                      <td>
                        <div className="v3-name"><div><Link className="v3-inline-link" to={`/v3/agents?id=${a.id}`}><b>{a.display_name || a.name}</b></Link><small>{a.name}</small></div></div>
                      </td>
                      <td><Chip>{a.method}</Chip></td>
                      <td className="num">v{a.version ?? "—"}</td>
                      {!gateless && <td>
                        {state?.endpoint_mode === "live" ? (
                          <Chip s="ok">live {state.live_version ?? "—"}
                            {state.candidate_version && state.candidate_version !== state.live_version
                              ? ` · cand ${state.candidate_version}` : ""}</Chip>
                        ) : state ? (
                          <Chip>{t("v3.agents.ungated")}</Chip>
                        ) : (
                          <Chip>{t("v3.ux.unknown")}</Chip>
                        )}
                      </td>}
                      <td className="num" style={{ color: "var(--v3-text-3)" }}>{ago(a.updated_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </Panel>
        <Panel title={t("v3.home.traffic")} end={<span className="mono">24h</span>}>
          {dash.loading && !dash.data ? (
            <Skeleton rows={3} />
          ) : dash.error ? (
            <Notice s="act">{t("v3.ux.trafficFailed")} {dash.error}{" "}
              <button type="button" className="v3-btn sm" onClick={dash.reload}>{t("v3.ux.retry")}</button>
            </Notice>
          ) : !tiles || !hasTraffic || series.length < 2 ? (
            <Empty title={t("v3.home.noTraffic")}>{t("v3.home.noTrafficSub")}</Empty>
          ) : (
            <div style={{ display: "grid", gap: 16 }}>
              <Spark values={series.map((b) => b.traces)} />
              <div className="v3-grid c3" style={{ gap: 10 }}>
                <Stat label={t("v3.home.traces")} value={tiles.traces.total.toLocaleString()} />
                <Stat label={t("v3.home.sessions")} value={tiles.sessions.total.toLocaleString()} />
                <Stat
                  label={t("v3.home.spend")}
                  value={tiles.tokens.est_cost_usd === null ? "—" : `$${tiles.tokens.est_cost_usd.toFixed(2)}`}
                />
              </div>
              {series.some((b) => b.errors > 0) && (
                <div>
                  <div className="v3-stat"><div className="label">{t("v3.home.errors")}</div></div>
                  <Spark values={series.map((b) => b.errors)} s="act" />
                </div>
              )}
            </div>
          )}
        </Panel>
      </div>

      <RecentTasks tasks={tasks.data} loading={tasks.loading} error={tasks.error} onRetry={tasks.reload} />

      {noAgents && (
        <div className="v3-grid v3-split">
          <Lifecycle />
          <ServiceHealthPanel info={overview.data} error={overview.error} onRetry={overview.reload} activeAgents={live} />
        </div>
      )}
    </div>
  );
}
