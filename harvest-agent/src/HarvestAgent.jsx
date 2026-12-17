import { useEffect, useState } from "react";
import {
  Routes, Route, Navigate, Outlet, useNavigate, useLocation, useParams,
} from "react-router-dom";
import JobDetailsView from "./JobDetailsView";
import EditJobModal from "./components/EditJobModal";
import RuleEngineConfig from "./RuleEngineConfig";
import OutreachHistoryPage from "./OutreachHistoryPage";
import OutreachThreadPage from "./OutreachThreadPage";
import Sidebar from "./components/Sidebar";
import ThemeStyles from "./components/ThemeStyles";
import IntroSplash from "./components/IntroSplash";
import NotificationBell from "./components/NotificationBell";
import LoginRequiredBanner from "./components/LoginRequiredBanner";
import ScrollRestoration, { useBackNavigation } from "./components/ScrollRestoration";
import { getJob, ApiError } from "./api";
import { mapApiJob, mapJobToDetail } from "./lib/jobsData";
import { HarvestDataProvider, useHarvestData } from "./HarvestDataContext";
import { useTenant } from "./TenantContext";
import JobsPage from "./pages/JobsPage";
import RunHistoryPage from "./pages/RunHistoryPage";
import RunDetailView from "./pages/RunDetailView";
import SourceRunsPage from "./pages/SourcesPage";
import LeadIntelligencePage from "./pages/LeadIntelligencePage";
import RecruiterContactFinderPage from "./pages/RecruiterContactFinderPage";
import RuleEngineRedesign from "./pages/RuleEngineRedesign";
import DemandSearchPage from "./demand/DemandSearchPage";
import PhoneLogsPage from "./pages/PhoneLogsPage";
import PhoneCallPage from "./pages/PhoneCallPage";
import UserRolesPage from "./pages/UserRolesPage";
import CompanyClassificationPage from "./pages/CompanyClassificationPage";
import ActiveLeadsPage from "./pages/ActiveLeadsPage";
import RFPDiscovery from "./pages/RFPDiscovery";
import RemindersPage from "./pages/RemindersPage";

/* Per-tenant route guard: a page whose feature flag is off for the current
 * tenant redirects to /jobs. Presentation-level only — the backend enforces
 * data access independently (RLS + tenant-scoped queries). */
function FeatureGate({ feature, children }) {
  const { hasFeature } = useTenant();
  if (!hasFeature(feature)) return <Navigate to="/jobs" replace />;
  return children;
}

/* Admin-only pages redirect everyone else to /jobs. Presentation only — the
 * admin endpoints 403 non-admins regardless. */
function AdminGate({ children }) {
  const { isAdmin } = useTenant();
  if (!isAdmin) return <Navigate to="/jobs" replace />;
  return children;
}

/* Phone logs: admins see every call, Business Leads only their own
 * (the backend scopes the rows); everyone else is redirected to /jobs. */
function PhoneLogsGate({ children }) {
  const { canViewPhoneLogs } = useTenant();
  if (!canViewPhoneLogs) return <Navigate to="/jobs" replace />;
  return children;
}

// Map the current pathname to the Sidebar's active nav key.
function activeKeyFromPath(pathname) {
  if (pathname.startsWith("/rules")) return "rules";
  if (pathname.startsWith("/library")) return "library";
  if (pathname.startsWith("/history")) return "history";
  if (pathname.startsWith("/sources")) return "sources";
  if (pathname.startsWith("/leads")) return "leads";
  if (pathname.startsWith("/contacts")) return "contacts";
  if (pathname.startsWith("/outreach") || pathname.startsWith("/mail")) return "outreach";
  if (pathname.startsWith("/demand")) return "demand";
  if (pathname.startsWith("/reminders")) return "reminders";
  if (pathname.startsWith("/phone-logs")) return "phone-logs";
  if (pathname.startsWith("/user-roles")) return "user-roles";
  if (pathname.startsWith("/company-classification")) return "company-classification";
  if (pathname.startsWith("/dynamic-360")) return "dynamic-360";
  return "jobs"; // "/", "/jobs", "/jobs/:id"
}

/* Shared layout for the sidebar-chrome pages (jobs/history/sources/leads/rules/
 * outreach): renders the single Sidebar + the routed page via <Outlet/>. The
 * full-page detail views (JobDetailsView, RunDetailView) render their own root
 * and sit OUTSIDE this layout, exactly as before. */
function AppLayout({ onLogout }) {
  const { jobsTotal, runsTotal } = useHarvestData();
  const { hasFeature } = useTenant();
  const location = useLocation();
  const navigate = useNavigate();
  const activeKey = activeKeyFromPath(location.pathname);
  return (
    <div className="ha-root">
      <ThemeStyles />
      <Sidebar
        activePage={activeKey}
        onNavigate={(key) => navigate(`/${key}`)}
        jobsCount={jobsTotal}
        runsCount={runsTotal}
        onLogout={onLogout}
        // Recruiter Contacts is a full-bleed console — keep the nav rail collapsed
        // (hover to peek) so the page gets the width.
        railCollapsed={activeKey === "contacts"}
      />
      <Outlet />
      {/* App-wide notifications (bell + toast) for every user: due follow-up calls
          always; inbound replies only for tenants with the outreach feature. */}
      <NotificationBell repliesEnabled={hasFeature("outreach")} />
    </div>
  );
}

// ── Route wrappers: read shared context + wire router navigation into the
// (otherwise unchanged) page components. onView/onNavigate become route pushes.
function JobsRoute() {
  const { pageSizeSel, setPageSizeSel } = useHarvestData();
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <JobsPage
      onNavigate={(key) => navigate(`/${key}`)}
      // Carry the current jobs URL (with its ?company=…&page=… query) as `from`, so
      // the detail view's Back returns to the exact filtered/paged list instead of
      // a bare /jobs that resets everything.
      onView={(dv) => navigate(`/jobs/${encodeURIComponent(dv.job.id)}`, { state: { job: dv.job, from: location.pathname + location.search } })}
      pageSizeSel={pageSizeSel} onPageSizeChange={setPageSizeSel}
      urlState
    />
  );
}

/**
 * /jobs/:jobId — full-page JobDetailsView. Uses the job passed in navigation
 * state, else fetches GET /jobs/{id} (a 403 shows the server's "assigned to" message).
 * Back returns to `state.from` (the filtered list URL) or /jobs.
 */
function JobDetailRoute() {
  const { jobId } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  // Back = history-back when opened in-app (a POP, so the list's scroll position
  // is restored), else the `from` list URL / Harvested Jobs.
  const goBack = useBackNavigation("/jobs");
  // Prefer the object passed via navigation state (instant); on a refresh/direct
  // link there's no in-memory list anymore (the jobs page is server-paginated),
  // so fetch the single record from GET /jobs/{id}.
  const stateJob = location.state?.job;
  const [fetchedJob, setFetchedJob] = useState(null);
  const [loadState, setLoadState] = useState(stateJob ? "done" : "loading");
  // Server message when the job can't be opened (a 403 names who it's assigned to).
  const [loadError, setLoadError] = useState("");
  // Edit job details (admins + business leads; the backend 403s a lead on a job
  // assigned to someone else). A save replaces the shown job in place.
  const { isAdmin, isBusinessLead } = useTenant();
  const canEdit = isAdmin || isBusinessLead;
  const [editing, setEditing] = useState(false);
  const [editedJob, setEditedJob] = useState(null);
  useEffect(() => { setEditing(false); setEditedJob(null); }, [jobId]);

  useEffect(() => {
    if (stateJob) return undefined;
    let cancelled = false;
    setLoadState("loading");
    setFetchedJob(null);
    setLoadError("");
    (async () => {
      try {
        const res = await getJob(jobId);
        if (!cancelled) {
          setFetchedJob(mapJobToDetail(mapApiJob(res)));
          setLoadState("done");
        }
      } catch (err) {
        if (cancelled) return;
        // 403: assigned to someone else — show who; 404 / unreachable: generic.
        setLoadError(err instanceof ApiError && err.status === 403 ? err.message : "");
        setLoadState("error");
      }
    })();
    return () => { cancelled = true; };
  }, [jobId, stateJob]);

  const job = editedJob || stateJob || fetchedJob;

  if (!job) {
    // Rendered outside the shared layout (no ThemeStyles here), so keep it
    // self-contained with inline styles.
    return (
      <div style={{ minHeight: "100vh", background: "#F8FAFC", padding: 40, color: "#64748B", fontFamily: 'ui-sans-serif,system-ui,"Segoe UI",Roboto,sans-serif' }}>
        {loadState === "loading" ? "Loading job…" : (
          <div>
            <div style={{ marginBottom: 12 }}>{loadError || "This job isn’t in the current list."}</div>
            <button
              onClick={() => navigate("/jobs")}
              style={{ background: "#fff", border: "1px solid #CBD5E1", color: "#2563EB", borderRadius: 8, padding: "8px 16px", fontSize: 14, cursor: "pointer" }}
            >
              Back to Harvested Jobs
            </button>
          </div>
        )}
      </div>
    );
  }
  // Detail views are full-page (own root, no sidebar) — render outside the layout
  // chrome by returning them directly from a route mounted above AppLayout.
  return (
    <>
      <JobDetailsView job={job} onBack={goBack} onEdit={canEdit && job.id ? () => setEditing(true) : undefined} />
      {editing && (
        <EditJobModal
          job={job}
          onClose={() => setEditing(false)}
          onSaved={(res) => setEditedJob({
            ...mapJobToDetail(mapApiJob(res.job)),
            assignedTo: res.job.assigned_to || null,
          })}
        />
      )}
    </>
  );
}

/** /library — JobsPage in My Workspace mode (only jobs assigned to the current user). */
function MyWorkspaceRoute() {
  const { pageSizeSel, setPageSizeSel } = useHarvestData();
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <JobsPage
      library
      onNavigate={(key) => navigate(`/${key}`)}
      // Back returns to the page My Workspace was opened from (e.g. Phone logs) — a
      // history POP, so that page's scroll comes back too. Opened in a new tab /
      // by direct link there's no earlier entry: go to Harvested Jobs.
      onBack={() => ((window.history.state?.idx ?? 0) > 0 ? navigate(-1) : navigate("/jobs"))}
      onView={(dv) => navigate(`/jobs/${encodeURIComponent(dv.job.id)}`, { state: { job: dv.job, from: location.pathname + location.search } })}
      pageSizeSel={pageSizeSel} onPageSizeChange={setPageSizeSel}
      urlState
    />
  );
}

/** /history — RunHistoryPage fed from the shared run-history context. */
function HistoryRoute() {
  const { runs, runsTotal, runsAggStats, runsLoading, runsError, fetchRuns } = useHarvestData();
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <RunHistoryPage
      runs={runs} runsTotal={runsTotal} runsAggStats={runsAggStats}
      loading={runsLoading} error={runsError} onRefresh={fetchRuns}
      onNavigate={(key) => navigate(`/${key}`)}
      // `from` lets the run page's Back go history-back to this exact list.
      onView={(runId) => navigate(`/history/${encodeURIComponent(runId)}`, { state: { from: location.pathname + location.search } })}
    />
  );
}

/** /history/:runId — full-page RunDetailView; opening a job returns here on Back. */
function RunDetailRoute() {
  const { runId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const goBack = useBackNavigation("/history");
  return (
    <RunDetailView
      runId={runId}
      onBack={goBack}
      // `from` = this run's page, so the job detail's Back returns here, not /jobs.
      onView={(dv) => navigate(`/jobs/${encodeURIComponent(dv.job.id)}`, { state: { job: dv.job, from: location.pathname + location.search } })}
    />
  );
}

/** /sources — SourceRunsPage wired to the shared harvest-running mutex. */
function SourcesRoute() {
  const { harvestRunning, setHarvestRunning } = useHarvestData();
  return <SourceRunsPage harvestRunning={harvestRunning} setHarvestRunning={setHarvestRunning} />;
}

/**
 * /rules — RuleEngineRedesign when the tenant has `ruleEngineRedesign`, else the
 * classic RuleEngineConfig (refreshes jobs + runs when a run completes).
 */
function RulesRoute() {
  const { jobsTotal, runsTotal, refreshAll, harvestRunning, setHarvestRunning } = useHarvestData();
  const { features } = useTenant();
  const navigate = useNavigate();
  // US client gets the redesigned Rule Engine (features.ruleEngineRedesign);
  // internal keeps the classic RuleEngineConfig unchanged.
  if (features.ruleEngineRedesign === true) return <RuleEngineRedesign />;
  return (
    <RuleEngineConfig
      onNavigate={(key) => navigate(`/${key}`)} jobsCount={jobsTotal} runsCount={runsTotal}
      onRunComplete={refreshAll} harvestRunning={harvestRunning} setHarvestRunning={setHarvestRunning}
    />
  );
}

/** Catch-all 404 page with a link back to Harvested Jobs. */
function NotFound() {
  const navigate = useNavigate();
  return (
    <main className="ha-main">
      <div style={{ padding: "64px 40px", textAlign: "center", color: "#64748B" }}>
        <div style={{ fontSize: 40, fontWeight: 800, color: "#1E293B" }}>404</div>
        <div style={{ marginTop: 8, marginBottom: 18 }}>That page doesn’t exist.</div>
        <button className="ha-btn ha-btn-secondary" onClick={() => navigate("/jobs")}>Go to Harvested Jobs</button>
      </div>
    </main>
  );
}

/* Page — owns the shared datasets/effects, provides them via context, and maps
 * URLs to pages via React Router. Auth gating stays in App.js (this whole tree
 * only mounts once authenticated), and the <BrowserRouter> lives there too. */
export default function HarvestAgent({ onLogout }) {
  return (
    <HarvestDataProvider>
      {/* One-time post-login intro splash — dissolves into the app (Harvested
          Jobs) rendering underneath. Plays once per login; skips on reduced motion. */}
      <IntroSplash />
      {/* App-wide "login needed → Open Live Browser" banner (every page, detail
          views included) — polls only our cheap GET /login-required. */}
      <LoginRequiredBanner />
      {/* Saves/restores window + table scroll per history entry, for every route
          (sidebar pages and the full-page detail views alike). */}
      <ScrollRestoration />
      <Routes>
        {/* Full-page detail views — own root/chrome, no shared sidebar (as before). */}
        <Route path="/jobs/:jobId" element={<JobDetailRoute />} />
        <Route path="/history/:runId" element={<RunDetailRoute />} />

        {/* Sidebar-chrome pages share one layout via <Outlet/>. Post-login the
            home ("/") lands straight on Harvested Jobs. Pages beyond a client
            tenant's feature set redirect to /jobs (FeatureGate). */}
        <Route element={<AppLayout onLogout={onLogout} />}>
          <Route index element={<Navigate to="/jobs" replace />} />
          <Route path="/jobs" element={<JobsRoute />} />
          <Route path="/library" element={<FeatureGate feature="jobs"><MyWorkspaceRoute /></FeatureGate>} />
          {/* Active Leads — jobs converted from My Workspace (demand count + due date). */}
          <Route path="/active-leads" element={<FeatureGate feature="jobs"><ActiveLeadsPage /></FeatureGate>} />
          <Route path="/history" element={<FeatureGate feature="history"><HistoryRoute /></FeatureGate>} />
          <Route path="/sources" element={<FeatureGate feature="sources"><SourcesRoute /></FeatureGate>} />
          <Route path="/leads" element={<FeatureGate feature="leads"><LeadIntelligencePage /></FeatureGate>} />
          <Route path="/contacts" element={<FeatureGate feature="contacts"><RecruiterContactFinderPage /></FeatureGate>} />
          <Route path="/rules" element={<FeatureGate feature="rules"><RulesRoute /></FeatureGate>} />
          <Route path="/outreach" element={<FeatureGate feature="outreach"><OutreachHistoryPage /></FeatureGate>} />
          <Route path="/mail/:id" element={<FeatureGate feature="outreach"><OutreachThreadPage /></FeatureGate>} />
          {/* Demand Search — landing, batch (?batch=) and job (?batch=&job=) views on
              one route: /demand/... itself is proxied to the API by nginx. */}
          <Route path="/demand" element={<FeatureGate feature="demand"><DemandSearchPage /></FeatureGate>} />
          <Route path="/reminders" element={<FeatureGate feature="jobs"><RemindersPage /></FeatureGate>} />
          <Route path="/phone-logs" element={<PhoneLogsGate><PhoneLogsPage /></PhoneLogsGate>} />
          <Route path="/phone-logs/:logId" element={<PhoneLogsGate><PhoneCallPage /></PhoneLogsGate>} />
          <Route path="/user-roles" element={<AdminGate><UserRolesPage /></AdminGate>} />
          <Route path="/company-classification" element={<AdminGate><CompanyClassificationPage /></AdminGate>} />
          {/* Dynamics 365 section → RFP / tender discovery. UI only for now — the page
              runs on its built-in mock data until the backend endpoints land. */}
          <Route path="/dynamic-360" element={<main className="ha-main"><RFPDiscovery /></main>} />
          <Route path="*" element={<NotFound />} />
        </Route>
      </Routes>
    </HarvestDataProvider>
  );
}
