import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import { Wrench, ArrowLeft, XCircle, Plus, TrendingUp } from "lucide-react";
import { getJobs, getJobsFacets, getActiveLeads, ApiError, downloadJsonUrl, downloadExcelUrl } from "../api";
import { C } from "../theme";
import { Select /* , StatCard */ } from "../components/ui";
import ExportButton from "../components/ExportButton";
import AddJobModal from "../components/AddJobModal";
import JobsTable, { PAGE_SIZE_OPTIONS } from "../components/JobsTable";
import { mapApiJob, fetchAllJobs, jobContact, pocKindLabel, partSourceLabel } from "../lib/jobsData";
import { csvCell } from "../lib/csv";
import { linkProps } from "../lib/openLink";
import { cacheRef } from "../lib/pageCache";
import { useHarvestData } from "../HarvestDataContext";
import { useTenant } from "../TenantContext";

/* ── Harvested Jobs page ─────────────────────────────────────────────── */
// Server-side pagination: only the current page of rows is ever loaded. The
// JobsTable (in serverMode) emits its filter/sort/page state via
// handleParamsChange, which fetches exactly that slice from GET /jobs; dropdown
// options and the header/footer stat counts come from GET /jobs/facets so they
// still span the whole dataset.
//
// `demand` reuses this page for Demand Search jobs (/demand?view=jobs): rows and
// facets are fetched with source=Demand, the Source filter is pinned to Demand,
// the harvest-only header actions are hidden and `demandTabs` (the Demand Search
// New search | All jobs tabs) render at the top. It keeps its own view cache,
// apart from Harvested Jobs'.
const DEMAND_SOURCE = "Demand";

// Classification stat cards. Each bucket maps to the GET /jobs server filter it
// applies; counts come from GET /jobs/facets stats. (Run Detail additionally shows
// a "Verified contacts" card — career-page verification_status — which is
// deliberately not offered here: the label read as "verified emails/phones".)
const BUCKETS = {
  direct:    { label: "Direct clients",    color: C.primary,   params: { hiring_entity: "Direct Client" } },
  gcc:       { label: "GCC companies",     color: C.secondary, params: { hiring_entity: "GCC" } },
  staffing:  { label: "Staffing firms",    color: "#7C3AED",   params: { hiring_entity: "Staffing Firm" } },
  ambiguous: { label: "Needs review",      color: "#D97706",   params: { hiring_entity: "Ambiguous" } },
  // My Workspace only: has the job been phoned yet (any logged call in Phone logs)?
  // "Contact already called": no call of its own, but its contact (same number +
  // company) was called on another job. "Not called yet": jobs WITH a phone number
  // and neither kind of call, one row per contact (phone-less jobs are in no call card).
  notcalled: { label: "Not called yet",    color: "#DC2626",   params: { called: "no", group: "contact" }, library: true },
  contactcalled: { label: "Contact already called", color: "#0E7490", params: { called: "contact" }, library: true },
  called:    { label: "Called",            color: "#047857",   params: { called: "yes" }, library: true },
};

/**
 * Harvested Jobs page (also reused as My Workspace and Demand Jobs): date range, stat cards and
 * a server-paginated JobsTable fed by GET /jobs, with whole-dataset dropdowns/stats from
 * GET /jobs/facets, plus CSV / Excel / JSON export. Views are cached in HarvestDataContext so
 * returning to the same URL renders instantly and revalidates quietly.
 * @param {object} props
 * @param {Function} props.onNavigate - navigate by page key ("jobs", "library").
 * @param {Function} props.onView - open a job's detail view (passed to JobsTable).
 * @param {string|number} props.pageSizeSel - rows per page; onPageSizeChange sets it.
 * @param {boolean} [props.urlState] - let JobsTable sync its filters to the URL.
 * @param {boolean} [props.demand] - Demand Jobs mode: source pinned to "Demand", own cache.
 * @param {React.ReactNode} [props.demandTabs] - Demand Search tabs rendered in demand mode.
 * @param {boolean} [props.library] - My Workspace mode: only jobs assigned to the current user.
 */
const LIBRARY_VIEW = cacheRef("jobs:library");
const DEMAND_VIEW = cacheRef("jobs:demand");

export default function JobsPage({ onNavigate, onBack, onView, pageSizeSel, onPageSizeChange, urlState = false, demand = false, demandTabs = null, library = false }) {
  const { jobsViewRef: sharedViewRef } = useHarvestData();
  // Each mode keeps its own view cache (rows, stats, dates, card), so Back to any of
  // them redraws at once and lands on the saved scroll position. My Workspace and
  // Demand jobs live in module-level stores that outlive the page's unmount.
  const jobsViewRef = demand ? DEMAND_VIEW : library ? LIBRARY_VIEW : sharedViewRef;
  // Tenants without the rules feature (e.g. the India client) shouldn't see the
  // Rule Engine shortcut — FeatureGate would bounce the navigation anyway.
  const { hasFeature, canViewPhoneLogs } = useTenant();
  // My Workspace "Add job" (admins + business leads — POST /jobs/manual 403s others).
  const canAddJob = library && canViewPhoneLogs;
  const [addingJob, setAddingJob] = useState(false);
  // My Workspace: how many active leads I have (the header button's badge), and the
  // "moved to Active Leads" toast after a row's Convert.
  const [leadCount, setLeadCount] = useState(null);
  const [convertToast, setConvertToast] = useState("");
  useEffect(() => {
    if (!library) return undefined;
    let cancelled = false;
    getActiveLeads()
      .then((res) => { if (!cancelled) setLeadCount((res?.items || []).length); })
      .catch(() => { /* badge just stays hidden */ });
    return () => { cancelled = true; };
  }, [library]);
  useEffect(() => {
    if (!convertToast) return undefined;
    const t = setTimeout(() => setConvertToast(""), 6000);
    return () => clearTimeout(t);
  }, [convertToast]);
  const location = useLocation();
  // Seed from the persistent cache when we're returning to the SAME view (its URL
  // search matches what the cached rows were fetched for) — so the list renders
  // instantly and revalidates quietly, instead of blanking to a spinner. Dates
  // live in JobsPage state (not the URL), so they ride along in the cache too.
  const cache = jobsViewRef.current;
  const rowsSeed = cache && cache.search === location.search ? cache : null;

  const [startDate, setStartDate] = useState(rowsSeed?.dateFrom || "");
  const [endDate, setEndDate] = useState(rowsSeed?.dateTo || "");
  // Active classification card ("all" | a BUCKETS key). Like the dates it lives in
  // page state (not the URL), so it rides along in the view cache.
  // Another page can open My Workspace on a card (Phone logs → "Not called yet") via
  // navigation state; a My-Workspace-only card never applies on the other pages.
  const [bucket, setBucket] = useState(() => {
    // ?bucket= too, so a link opened in a new tab (no navigation state) lands on the card.
    const b = location.state?.bucket || new URLSearchParams(location.search).get("bucket")
      || rowsSeed?.bucket || "all";
    return BUCKETS[b] && (!BUCKETS[b].library || library) ? b : "all";
  });
  const [pageJobs, setPageJobs] = useState(rowsSeed?.jobs || []);
  const [pageTotal, setPageTotal] = useState(rowsSeed?.total || 0);
  const [pageLoading, setPageLoading] = useState(!rowsSeed);
  const [pageError, setPageError] = useState("");
  const [facets, setFacets] = useState(cache?.facets || null);
  // Stat counts for the CURRENT filters (GET /jobs/facets with the filter params,
  // minus the active bucket's own params so every bucket card keeps its count).
  // null = use the unfiltered facets' stats (no filters, or not fetched yet).
  const [filteredStats, setFilteredStats] = useState(rowsSeed?.filteredStats?.data ?? null);
  const [filtersActive, setFiltersActive] = useState(!!rowsSeed?.filteredStats?.active);
  const [exporting, setExporting] = useState(false);
  const [exportFormat, setExportFormat] = useState("csv");
  // Monotonic request counter — a response only lands if no newer request has
  // started since (fast typing / rapid filter clicks can overlap fetches).
  const seqRef = useRef(0);
  const lastParamsRef = useRef(null);
  // On a cache-seeded remount, keep the cached rows visible while revalidating
  // instead of flashing the loading state: a fetch for the SAME params the
  // cached rows came from is quiet. Matched on the params themselves, not on
  // "first fetch since mount" — StrictMode (dev) runs effects twice, and a
  // run-once flag made the second, identical fetch blank the table, which
  // broke Back's scroll restore (top first, then a late jump). The first
  // fetch for different params clears it, so real filter changes still load.
  const seedSigRef = useRef(rowsSeed?.paramsSig ?? null);
  // Stats fetch bookkeeping: own seq counter (stale-response guard), the
  // signature of the params last requested (a pure page/size/sort change keeps
  // it, so no refetch) and the pending debounce timer.
  const statsSeqRef = useRef(0);
  const statsSigRef = useRef(null);
  const statsTimerRef = useRef(null);
  useEffect(() => () => clearTimeout(statsTimerRef.current), []);

  // The facets params that carry no user filter for this page mode — the
  // base facets fetch (global dropdowns + the page scope's stats) uses `statsBase`, which is also what the stats
  // params reduce to when the user hasn't filtered anything.
  const facetBase = useMemo(() => (demand ? { source: DEMAND_SOURCE } : {}), [demand]);
  const statsBase = useMemo(
    () => ({ ...facetBase, ...(library ? { assigned_to_me: true } : {}) }),
    [facetBase, library]
  );

  /** Fetch filter-scoped stats for the params JobsTable emitted (debounced, seq-guarded).
   * Drops pagination/sort and the active bucket's own params; skips the request when
   * nothing changed since the last one (page flips) unless `force`. */
  const updateStats = useCallback((params, force = false) => {
    const { page, page_size, sort_by, sort_order, ...rest } = params || {};
    const bucketKey = Object.keys(BUCKETS).find((k) =>
      Object.entries(BUCKETS[k].params).every(([pk, pv]) => rest[pk] === pv));
    if (bucketKey) Object.keys(BUCKETS[bucketKey].params).forEach((pk) => { delete rest[pk]; });
    // Normalise: drop empty values and sort keys so the signature is stable.
    const clean = {};
    Object.keys(rest).sort().forEach((k) => {
      const v = rest[k];
      if (v !== undefined && v !== null && v !== "" && v !== false) clean[k] = v;
    });
    const sig = JSON.stringify(clean);
    if (!force && sig === statsSigRef.current) return;
    statsSigRef.current = sig;
    const active = sig !== JSON.stringify(Object.fromEntries(Object.entries(statsBase).sort()));
    setFiltersActive(active);
    clearTimeout(statsTimerRef.current);
    const seq = ++statsSeqRef.current;
    // Same params as the base facets fetch → its stats already cover it.
    if (sig === JSON.stringify(Object.fromEntries(Object.entries(statsBase).sort()))) {
      setFilteredStats(null);
      jobsViewRef.current = { ...(jobsViewRef.current || {}), filteredStats: { sig, data: null, active } };
      return;
    }
    statsTimerRef.current = setTimeout(async () => {
      try {
        const f = await getJobsFacets(clean);
        if (seq !== statsSeqRef.current) return; // superseded by a newer filter set
        const data = f?.stats || null;
        setFilteredStats(data);
        jobsViewRef.current = { ...(jobsViewRef.current || {}), filteredStats: { sig, data, active } };
      } catch {
        // Keep the previous counts; the jobs fetch's own banner covers an outage.
        if (seq === statsSeqRef.current) statsSigRef.current = null; // retry next change
      }
    }, 300);
  }, [jobsViewRef, statsBase]);

  const handleParamsChange = useCallback(async (params, { background = false } = {}) => {
    lastParamsRef.current = params;
    updateStats(params);
    const seq = ++seqRef.current;
    const paramsSig = JSON.stringify(params);
    // `background`: a refetch of the same view after an in-place change — keep the
    // rows on screen instead of flashing "Loading".
    const quiet = background || (seedSigRef.current !== null && paramsSig === seedSigRef.current);
    if (!quiet) seedSigRef.current = null;
    setPageLoading(!quiet);
    setPageError("");
    // The URL search these params belong to. JobsTable syncs the URL in an
    // effect that runs right after the one calling us, so read it a microtask
    // later (once that effect flush is done) — still well before the response.
    let requestSearch = null;
    Promise.resolve().then(() => { requestSearch = window.location.search; });
    try {
      const res = await getJobs(params);
      if (seq !== seqRef.current) return; // superseded by a newer request
      const mapped = (res.jobs || []).map(mapApiJob);
      setPageJobs(mapped);
      setPageTotal(res.total || 0);
      setPageLoading(false);
      // Cache this exact view so returning to it is instant. Keyed by the URL
      // search (filters/page/sort) + the date range that produced these rows —
      // skipped if the URL moved on meanwhile (debounced keyword typed further,
      // page reset pending, navigated away), so rows never land under another
      // view's key.
      if (requestSearch === window.location.search) {
        jobsViewRef.current = {
          ...(jobsViewRef.current || {}),
          search: requestSearch,
          paramsSig,
          jobs: mapped,
          total: res.total || 0,
          dateFrom: params.date_from || "",
          dateTo: params.date_to || "",
          bucket: Object.keys(BUCKETS).find((k) =>
            Object.entries(BUCKETS[k].params).every(([pk, pv]) => params[pk] === pv)) || "all",
        };
      }
    } catch (err) {
      if (seq !== seqRef.current) return;
      setPageError(
        err instanceof ApiError
          ? `Could not load jobs: ${err.message}`
          : "Could not reach the harvest backend. Is it running on the configured API URL?"
      );
      setPageJobs([]);
      setPageTotal(0);
      setPageLoading(false);
    }
  }, [jobsViewRef, updateStats]);

  // Dropdown distincts are global either way; the base stats must cover the page's
  // own scope (My Workspace → only my assigned jobs), or the cards would show the
  // whole dataset until the filtered stats land.
  // Seq-guarded like the stats: back-to-back refreshes (two quick unassigns) must
  // not let an older response land last and put stale counts over fresh rows.
  const facetsSeqRef = useRef(0);
  const fetchFacets = useCallback(async () => {
    const seq = ++facetsSeqRef.current;
    try {
      const f = await getJobsFacets(statsBase);
      if (seq !== facetsSeqRef.current) return; // superseded by a newer fetch
      setFacets(f);
      // Unfiltered facets (dropdown options + whole-dataset stats) are
      // filter-independent, so cache them globally.
      jobsViewRef.current = { ...(jobsViewRef.current || {}), facets: f };
    } catch {
      // Dropdowns fall back to "All"-only and stats render as 0; the jobs
      // fetch's own error banner covers a backend outage.
    }
  }, [jobsViewRef, statsBase]);
  useEffect(() => { fetchFacets(); }, [fetchFacets]);

  // Re-read counts and rows after a change made in the table (unassign, call
  // logged…) so the stat cards keep matching the rows below them.
  const refresh = useCallback(() => {
    fetchFacets();
    if (lastParamsRef.current) {
      updateStats(lastParamsRef.current, true);
      handleParamsChange(lastParamsRef.current, { background: true });
    }
  }, [fetchFacets, handleParamsChange, updateStats]);

  // Date range is a server-side filter now (date_from/date_to) — JobsTable
  // folds these into every emitted params object.
  const serverExtraParams = useMemo(
    () => ({
      date_from: startDate, date_to: endDate,
      ...(demand ? { source: DEMAND_SOURCE } : {}),
      ...(library ? { assigned_to_me: true } : {}),
      ...(BUCKETS[bucket]?.params || {}),
    }),
    [startDate, endDate, demand, library, bucket]
  );

  // Filter-scoped stats when filters are active (falls back to the unfiltered
  // facets' stats — also what an older backend that ignores the params returns).
  const stats = filteredStats || facets?.stats || {};
  // Header count: the exact GET /jobs total (incl. an active bucket card) once
  // filters are applied; the stats total otherwise.
  const isFiltered = filtersActive || bucket !== "all";
  const headTotal = isFiltered ? pageTotal : (stats.total || 0);
  const plural = (n) => (n === 1 ? "" : "s");

  /** Export in the selected format: JSON / Excel navigate to the backend download URLs; CSV is
   * built client-side by exportCsv(). */
  function doExport() {
    if (exportFormat === "json") { window.location.href = downloadJsonUrl(); return; }
    if (exportFormat === "excel") { window.location.href = downloadExcelUrl(); return; }
    exportCsv();
  }

  // Export the FULL filtered dataset, not just the loaded page: re-run the
  // current filter params without pagination through fetchAllJobs (which pulls
  // every matching page) and build the CSV from all rows.
  /** Fetch every row matching the current filters and download them as a CSV file
   * (cells escaped by csvCell, so formula-like values are neutralised). */
  async function exportCsv() {
    if (exporting) return;
    setExporting(true);
    try {
      const { page, page_size, ...filterParams } = lastParamsRef.current || {};
      const { rows } = await fetchAllJobs(filterParams);
      // Contact columns come from jobContact() — the same values the table cells
      // show, incl. the Company-tagged contact, for every source.
      const header = ["Job title", "Company", "Source", "Filter status", "Filter reason", "POC", "POC type", "Posted date", "Email", "Email source", "Mobile", "Mobile source", "Contact", "LinkedIn", "Job description"];
      const lines = rows.map((j) => {
        const c = jobContact(j);
        return [
          j.title, j.company, c.source, j.passedFilter ? "Qualified" : "Flagged", j.filterReason || "—",
          c.pocName || "—", pocKindLabel(c.pocKind), j.postedDate || "—",
          c.email || "—", partSourceLabel(c.emailParts), c.phone || "—", partSourceLabel(c.phoneParts),
          c.phone || "—", c.linkedin || "—", j.jobDescription || "—",
        ].map(csvCell).join(","); // csvCell neutralises =, +, -, @ formula injection
      });
      // Prepend a UTF-8 BOM so Excel detects the encoding — without it Excel reads
      // the file as Windows-1252 and turns the "—" placeholder into "â€"".
      const blob = new Blob([String.fromCharCode(0xFEFF) + [header.join(","), ...lines].join("\n")], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = demand ? "demand-jobs.csv" : "harvested-jobs.csv"; a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      setPageError(
        err instanceof ApiError
          ? `Could not export jobs: ${err.message}`
          : "Could not reach the harvest backend to export. Is it running on the configured API URL?"
      );
    } finally {
      setExporting(false);
    }
  }

  return (
    <main className="ha-main">
      <div className="ha-pagehead">
        <div className="ha-pagehead-titles">
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            {library && (
              <button
                className="ha-btn ha-btn-secondary"
                style={{ display: "inline-flex", alignItems: "center", gap: 6, height: 34, padding: "0 14px" }}
                onClick={onBack || (() => onNavigate("jobs"))}
              >
                <ArrowLeft size={15} /> Back
              </button>
            )}
            <h1>{library ? "My Workspace" : demand ? "Demand Jobs" : "Harvested Jobs"}</h1>
          </div>
          <p className="ha-sub">
            {pageLoading && !facets ? "Loading…" : library
              ? isFiltered
                ? `${headTotal} matching assigned job${plural(headTotal)}`
                : `${headTotal} assigned job${plural(headTotal)} awaiting outreach`
              : demand
                ? isFiltered
                  ? `${headTotal} matching Demand Search job${plural(headTotal)}`
                  : `${headTotal} Demand Search job${plural(headTotal)} from uploaded and manually added requirements`
                : isFiltered
                  ? `${headTotal} matching posting${plural(headTotal)}`
                  : `${headTotal} harvested posting${plural(headTotal)} · ${stats.qualified || 0} qualified · ${stats.flagged || 0} flagged`}
          </p>
        </div>
        <div className="ha-pagehead-actions">
          {library && (
            <a
              className="ha-btn ha-btn-secondary"
              {...linkProps("/active-leads", () => onNavigate("active-leads"))}
              title="Open Active Leads — the jobs you converted, with their demand and due dates"
              style={{
                textDecoration: "none", display: "inline-flex", alignItems: "center", gap: 8,
                height: 36, padding: "0 14px", borderRadius: 999, fontSize: 13.5, fontWeight: 700,
                whiteSpace: "nowrap", boxSizing: "border-box",
              }}
            >
              <TrendingUp size={15} color={C.primary} /> Active Leads
              {leadCount !== null && (
                <span style={{
                  fontSize: 11.5, fontWeight: 700, borderRadius: 999, padding: "1px 8px", minWidth: 20, textAlign: "center",
                  background: leadCount ? C.primary : C.border, color: leadCount ? "#fff" : C.textSoft,
                }}>{leadCount}</span>
              )}
            </a>
          )}
          {canAddJob && (
            <button
              className="ha-btn"
              onClick={() => setAddingJob(true)}
              title="Add a job by hand — it is assigned to you"
              style={{
                display: "inline-flex", alignItems: "center", gap: 7,
                height: 36, padding: "0 26px", minWidth: 150, justifyContent: "center", borderRadius: 999,
                fontSize: 13.5, fontWeight: 700, color: "#fff",
                border: `1px solid ${C.primary}`, background: C.primary,
                cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
              }}
            >
              <Plus size={15} /> Add job
            </button>
          )}
          {/* Shown to every role (business leads included) — a solid, accented pill so
              it isn't missed among the header actions. A plain click opens it in this
              tab (Back returns to this list); Ctrl/Cmd/middle-click opens a new tab. */}
          {!library && !demand && (<>
            <a
              className="ha-btn"
              {...linkProps("/library", () => (onNavigate ? onNavigate("library") : window.location.assign("/library")))}
              title="Open My Workspace — the jobs assigned to you (Ctrl/middle-click for a new tab)"
              style={{
                textDecoration: "none",
                display: "inline-flex", alignItems: "center", gap: 7,
                height: 36, padding: "0 16px", borderRadius: 999,
                fontSize: 13.5, fontWeight: 700, color: "#fff",
                border: `1px solid ${C.primary}`, background: C.primary,
                boxShadow: `0 0 0 3px ${C.primary}26, 0 4px 12px ${C.primary}40`,
                cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
              }}
            >
              <Wrench size={14} /> My Workspace
            </a>
          </>)}
          {!library && (
            <ExportButton format={exportFormat} onFormatChange={setExportFormat} onExport={doExport} exporting={exporting} />
          )}
        </div>
      </div>

      <div className="ha-pagebody">
        {demand && demandTabs}
        {pageError && <div className="ha-errbanner">{pageError}</div>}

        <div className="ha-daterow">
          <span style={{ fontSize: 13, fontWeight: 600, color: C.text }}>Posted between</span>
          <input type="date" className="ha-input" value={startDate} onChange={(e) => setStartDate(e.target.value)} />
          <span style={{ color: C.textSoft }}>to</span>
          <input type="date" className="ha-input" value={endDate} onChange={(e) => setEndDate(e.target.value)} />
          {(startDate || endDate) && (
            <button className="ha-btn ha-btn-secondary" style={{ height: 34, boxSizing: "border-box", padding: "0 14px" }} onClick={() => { setStartDate(""); setEndDate(""); }}>Clear dates</button>
          )}
          <div style={{ marginLeft: "auto" }}>
            <Select label="Rows per page" value={pageSizeSel} onChange={onPageSizeChange} options={PAGE_SIZE_OPTIONS} />
          </div>
        </div>
        {/* Previous stat cards — replaced by the clickable classification cards below.
        <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          <StatCard value={stats.total || 0} label={demand ? "Total Demand jobs" : "Total harvested"} color={C.accent} />
          <StatCard value={stats.companies || 0} label="Companies sourced" color={C.primary} />
          <StatCard value={stats.pocs || 0} label="POCs identified" color={C.primary} />
        </div>
        */}
        {/* Classification cards: clicking one filters the jobs to that bucket
            server-side (hiring_entity); clicking it again — or the chip — clears it.
            Counts follow the user's filters (GET /jobs/facets with the filter params;
            each bucket's own filter is left out so every card keeps its count). */}
        {/* One grid: the stat cards (call status, classification and contact counts
            for the same filtered rows) share a single row, up to 10 per row
            (.ha-runstats sizes its columns to the card count). */}
        <div className="ha-runstats ha-jobstats">
          {[
            { key: "all", value: stats.total || 0, label: demand ? "Total Demand jobs" : "Jobs found", color: C.accent },
            // My Workspace leads with its call cards; the other pages don't show them.
            ...Object.entries(BUCKETS)
              .filter(([, b]) => (library ? true : !b.library))
              .sort(([, a], [, b]) => Number(!!b.library) - Number(!!a.library))
              .map(([key, b]) => ({ key, value: stats[key] || 0, label: b.label, color: b.color })),
          ].map((card) => {
            const active = bucket === card.key;
            return (
              <button
                key={card.key}
                type="button"
                className={"ha-runstat ha-runstat-btn" + (active ? " ha-runstat-active" : "")}
                aria-pressed={active}
                title={card.key === "all" ? "Show all jobs"
                  : card.key === "notcalled"
                    ? `${card.value} contact${card.value === 1 ? "" : "s"} with a phone number nobody has called (${stats.notcalled_jobs ?? card.value} jobs) — one row per contact. Jobs without a phone number aren't counted.`
                    : `Filter jobs to ${card.label}`}
                onClick={() => setBucket((b) => (b === card.key ? "all" : card.key))}
                style={active ? { boxShadow: `inset 0 0 0 2px ${card.color}` } : undefined}
              >
                <b style={{ color: card.color }}>{card.value}</b><span>{card.label}</span>
              </button>
            );
          })}
          {[
            { key: "emails", value: stats.unique_emails ?? stats.with_email ?? 0, label: "Emails", color: C.primary,
              title: `Distinct email addresses on these jobs. Jobs with email: ${stats.with_email || 0} (${stats.with_poster_email || 0} job/recruiter · ${stats.with_company_email || 0} company contact)` },
            { key: "contacts", value: stats.unique_phones ?? stats.with_phone ?? 0, label: "Contacts", color: C.secondary,
              title: `Distinct phone numbers on these jobs (a number shared by several jobs or a recruiter counts once). Jobs with: ${stats.with_email || 0} email (${stats.with_poster_email || 0} job/recruiter · ${stats.with_company_email || 0} company contact) · ${stats.with_phone || 0} phone · ${stats.with_linkedin || 0} LinkedIn` },
            { key: "linkedin", value: stats.unique_linkedin ?? stats.with_linkedin ?? 0, label: "LinkedIn", color: "#0A66C2",
              title: `Distinct LinkedIn profiles on these jobs. Jobs with LinkedIn: ${stats.with_linkedin || 0}` },
          ].map((card) => (
            <div key={card.key} className="ha-runstat" title={card.title}>
              <b style={{ color: card.color }}>{card.value}</b><span>{card.label}</span>
            </div>
          ))}
        </div>
        {bucket !== "all" && (
          <div>
            <button className="ha-pill" onClick={() => setBucket("all")} title="Clear card filter"
              style={{ background: C.pale, color: C.secondary, border: "1px solid " + C.border, display: "inline-flex", alignItems: "center", gap: 6, cursor: "pointer" }}>
              {BUCKETS[bucket].label} <XCircle size={12} />
            </button>
          </div>
        )}

        <JobsTable
          jobs={pageJobs}
          onView={onView}
          loading={pageLoading}
          serverMode
          serverTotal={pageTotal}
          facets={facets}
          onParamsChange={handleParamsChange}
          serverExtraParams={serverExtraParams}
          minWidth={library ? 1278 : 1410}
          workspace={library}
          onDataChanged={refresh}
          onConverted={library ? (lead, job) => {
            setLeadCount((n) => (n ?? 0) + 1);
            setConvertToast(`${job.title} moved to Active Leads`);
          } : undefined}
          pageSize={Number(pageSizeSel)}
          urlState={urlState}
          lockedSource={demand ? DEMAND_SOURCE : ""}
          emptyMessage={library
            ? (canAddJob
              ? "Your workspace is empty. Self-assign jobs from the Harvested Jobs page, or use Add job to enter one by hand."
              : "Your workspace is empty. Self-assign jobs from the Harvested Jobs page to add them here.")
            : demand
              ? "No Demand jobs match your search. Upload or add requirements from New search."
              : "No postings match your search. Run a harvest from the Rule Engine to collect jobs."}
        />

        <div style={{ display: "flex", justifyContent: "space-between", padding: "0 4px", fontSize: 12, color: C.textSoft }}>
          <span>Showing {pageJobs.length} of {pageTotal} matching posting{plural(pageTotal)}</span>
        </div>
      </div>
      {convertToast && (
        <div role="status" style={{
          position: "fixed", left: "50%", bottom: 26, transform: "translateX(-50%)", zIndex: 1100,
          background: "#0F2A4A", color: "#fff", borderRadius: 10, padding: "12px 16px",
          display: "flex", alignItems: "center", gap: 14, fontSize: 13.5,
          boxShadow: "0 10px 30px rgba(15,23,42,.35)",
        }}>
          <span>{convertToast}</span>
          <button type="button" onClick={() => { setConvertToast(""); onNavigate("active-leads"); }}
            style={{ background: "none", border: "none", color: "#93C5FD", fontWeight: 700, fontSize: 13.5, padding: 0, cursor: "pointer", fontFamily: "inherit" }}>
            View
          </button>
        </div>
      )}
      {addingJob && (
        <AddJobModal
          onAdded={refresh}
          onOpenJob={(id) => { setAddingJob(false); onNavigate(`jobs/${encodeURIComponent(id)}`); }}
          onClose={() => setAddingJob(false)}
        />
      )}
    </main>
  );
}
