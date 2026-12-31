import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Search, Mail, Lock, Pencil, ExternalLink, UserMinus, ArrowUpDown, ArrowUp, ArrowDown, TrendingUp } from "lucide-react";
import RowActionsMenu from "./RowActionsMenu";
import ConvertLeadModal from "./ConvertLeadModal";
import { phoneCountry } from "../lib/phoneCountry";
import EmailComposeModal from "./EmailComposeModal";
import LinkedInMessageModal from "./LinkedInMessageModal";
import PhoneVerifyModal, {
  PhoneVerifyStyles, PhoneVerifyButton, PhoneVerifyBadge, PhoneFlagTag, phoneBlocked, callFromView,
  callForPhone, outcomeDetailText,
} from "./PhoneVerify";
import AssignJobModal, { AssignJobStyles, AssignCell, AssignToLeadModal, useCurrentUserEmail, isAssignedToOther } from "./AssignJob";
import { getOutreachStatus, getPhoneVerifications, logPhoneCall, getPhoneCallLog, getLatestJobComments, unassignJob, deletePhoneCallLog, rejectFeedLead, restoreFeedLead } from "../api";
import JobCommentModal, { JobCommentStyles, WorkspaceCommentCell, pickWorkspaceComment } from "./JobComments";
import { isMaskedPhone, maskPhone, whatsAppHref } from "../lib/phoneMask";
import { ContactedBadge, hasEarlierCalls, callLabel, callTone, shortDate } from "./ContactHistory";import { C } from "../theme";
import { isPlainLeftClick } from "../lib/openLink";
import { useTenant } from "../TenantContext";
import {
  WhatsAppIcon, LinkedInIcon, SourceChip, SortHeader, PlainHeader,
  Select, SearchableSelect, MultiSelect, ContactActionBtn, DualContact, CompanySizeCell, PocCell,
  FilterStatusBadge,
  FeedStatusPill,
} from "./ui";
import { mapJobToDetail, jobContact, phoneKey, sortSources, SOURCE_ORDER } from "../lib/jobsData";
import { CONTACT_FILTER_OPTIONS, CLIENT_CONTACT_FILTER_OPTIONS, jobMatchesContact } from "../lib/contactFilter";
import { FEED_STATUSES, FEED_STATUS_FILTER_OPTIONS } from "../lib/feedStatus";

// Same chip colours as the Phone logs page's call outcomes.
const OUTCOME_TONES = {
  good: { color: "#047857", bg: "#ECFDF3" },
  info: { color: "#1D4ED8", bg: "#EFF6FF" },
  warn: { color: "#B45309", bg: "#FFFBEB" },
  bad: { color: "#DC2626", bg: "#FEF2F2" },
};

// My Workspace: the latest call's outcome chip, then its details + who called when
// on one line (two lines per row; full text in the tooltips).
function CallOutcomeCell({ call }) {
  if (!call) return <span style={{ color: "#94A3B8", fontSize: 12.5 }}>Not called yet</span>;
  const t = OUTCOME_TONES[callTone(call.status, call.outcome)] || OUTCOME_TONES.bad;
  const label = callLabel(call.status, call.outcome);
  const meta = [outcomeDetailText(call.details), call.by && `by ${call.by}`, shortDate(call.at), call.inherited && "on another job"]
    .filter(Boolean).join(" · ");
  return (
    <div style={{ minWidth: 0 }}>
      <span title={label} style={{
        display: "inline-block", maxWidth: "100%", boxSizing: "border-box", verticalAlign: "top",
        padding: "2px 8px", borderRadius: 6, fontSize: 12.5, fontWeight: 600, color: t.color, background: t.bg,
        whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis",
      }}>
        {label}
      </span>
      {meta && <span className="ha-ws-sub" style={{ fontSize: 11.5 }} title={meta}>{meta}</span>}
    </div>
  );
}

// My Workspace: sort button for the combined "Job title · Company" header (same
// look/behaviour as SortHeader, without its own <th>).
function SortBtn({ label, col, sort, setSort }) {
  const active = sort.col === col;
  const Glyph = !active ? ArrowUpDown : sort.dir === "asc" ? ArrowUp : ArrowDown;
  return (
    <button type="button" className="ha-sortbtn" style={{ color: active ? C.primary : C.textSoft, fontSize: 11, padding: 0 }}
      onClick={() => setSort((s) => (s.col === col ? { col, dir: s.dir === "asc" ? "desc" : "asc" } : { col, dir: "asc" }))}>
      {label}<Glyph size={12} />
    </button>
  );
}

// My Workspace: "+91" style phone → "India · +91" (null when not international).
function phoneCountryText(phone) {
  const pc = phoneCountry(phone);
  return pc ? `${pc.country} · ${pc.code}` : "";
}

// Apollo phone status of the job's recruiter: "Verified" when Apollo marked the
// recruiter's (shown) number valid, "Phone pending" while an async Apollo phone is
// on its way and the row has no number yet. Renders nothing otherwise.
function ApolloPhoneChip({ job, contact }) {
  const status = (job.mobileRecruiterStatus || "").toUpperCase();
  const recruiterShown = contact.phoneParts.some((p) => p.variant === "recruiter" || p.val === job.mobileRecruiter);
  if (status === "VERIFIED" && job.mobileRecruiter && recruiterShown) {
    return (
      <span title="Apollo verified this recruiter number" style={{
        display: "inline-block", marginTop: 3, padding: "1px 7px", borderRadius: 999, fontSize: 10.5,
        fontWeight: 700, color: "#15803D", background: "#F0FDF4", border: "1px solid #BBF7D0",
      }}>Verified</span>
    );
  }
  if (status === "PENDING" && !contact.phone) {
    return (
      <span title="Phone requested from Apollo — it is delivered asynchronously" style={{
        display: "inline-block", padding: "1px 7px", borderRadius: 999, fontSize: 10.5,
        fontWeight: 700, color: "#B45309", background: "#FFF7ED", border: "1px solid #FED7AA",
      }}>Phone pending</span>
    );
  }
  return null;
}

// Company-size filter options. Named tiers map to the LinkedIn employee bands
// captured per job (backend app/core/company_size.py); "unknown" catches jobs
// with no detected band (and non-LinkedIn sources). Display-only — filters which
// harvested rows are shown, never drops data.
const COMPANY_SIZE_FILTER_OPTIONS = [
  { value: "all", label: "All sizes" },
  { value: "Small", label: "Small · 2–200" },
  { value: "Medium", label: "Medium · 201–1,000" },
  { value: "Large", label: "Large · 1,001–10,000" },
  { value: "Enterprise", label: "Enterprise · 10,001+" },
  { value: "unknown", label: "Unknown" },
];

// Job type filter: Full-Time vs Contractual from the source's own employment-type
// label (or the run's enforced LinkedIn/Dice search filter) — never guessed from the
// description. "not_specified" = no such data; part-time/internship rows show under All.
const JOB_TYPE_FILTER_OPTIONS = [
  { value: "all", label: "All job types" },
  { value: "full_time", label: "Full-Time" },
  { value: "contract", label: "Contractual" },
  { value: "not_specified", label: "Not specified" },
];

// Review: "flagged" = rows kept for a manual check (passed_filter=false — e.g.
// LinkedIn Feed posts the pipeline would drop), or one LinkedIn Feed review status.
const REVIEW_FILTER_OPTIONS = [
  { value: "all", label: "All" },
  { value: "qualified", label: "Qualified" },
  { value: "flagged", label: "Flagged for review" },
  { value: "rejected", label: "Rejected by admin" },
  ...FEED_STATUS_FILTER_OPTIONS,
];

const FEED_SOURCE = "LinkedIn Feed";

// LinkedIn Feed review-status pill (else the amber "Flagged" pill for a flagged
// row without one), plus a one-line reason on flagged rows, under the size.
function FlaggedNote({ job }) {
  const flagged = job.passedFilter === false;
  const hasStatus = !!FEED_STATUSES[job.feedStatus];
  if (!flagged && !hasStatus) return null;
  return (
    <div style={{ marginTop: 4, display: "flex", flexDirection: "column", alignItems: "flex-start", gap: 2, maxWidth: 170 }}>
      {hasStatus
        ? <FeedStatusPill status={job.feedStatus} reason={job.filterReason} />
        : <FilterStatusBadge passed={false} reason={job.filterReason} />}
      {flagged && job.filterReason && (
        <span title={job.filterReason}
          style={{ fontSize: 11, color: "#B45309", maxWidth: "100%", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
          {job.filterReason.replace(/^Would be dropped:\s*/i, "")}
        </span>
      )}
    </div>
  );
}

/**
 * Shared jobs table used by both the Harvested Jobs page (JobsPage) and the
 * run-history per-run view (RunDetailView). Owns the Source/Company/Contact/Job/
 * POC/search filter bar, sorting, and the WhatsApp/Email/LinkedIn contact-action
 * icons (with the LLM Email + LinkedIn composer modals). `preFilter` lets the
 * parent add its own predicate (date range on the Harvested Jobs page; classification
 * bucket in the run view). The filtered+sorted rows are reported back via
 * `onFilteredChange` so the parent can drive its own stats/export/footer.
 */
// Options for the "Rows per page" selector on the Harvested Jobs and per-run
// views. On the Harvested Jobs page this is the server page size (each page is
// fetched on demand); on the per-run view it's the client-side display page
// size over the run's fully-loaded rows.
export const PAGE_SIZE_OPTIONS = [
  { value: "50", label: "50" },
  { value: "100", label: "100" },
  { value: "200", label: "200" },
  { value: "500", label: "500" },
];

// Fallback display page size when no explicit "Rows per page" is provided.
const DEFAULT_DISPLAY_PAGE_SIZE = 100;

const NO_OUTREACH_TITLE = "No outreach for Demand Search jobs";

// Re-exported so existing `import { isPlainLeftClick } from "../components/JobsTable"` keep working.
export { isPlainLeftClick };

/**
 * The harvested-jobs table: filter bar (source, company, size, locations, job, contact,
 * POC, free-text search), sortable columns, pagination, and per-row actions —
 * self-assign, outreach email / LinkedIn message modals, and phone-call verification.
 * Fetches outreach state (GET /outreach/status) and latest phone calls
 * (GET /phone-verifications/latest) for just the visible rows.
 *
 * Two modes: client mode filters/sorts/pages `jobs` in memory (e.g. a run's results);
 * `serverMode` treats `jobs` as one server page and emits GET /jobs query params via
 * `onParamsChange`, taking dropdown options from `facets` and counts from
 * `serverTotal`. With `urlState`, filter/search/sort/page are mirrored to the URL.
 * @param {object} props
 * @param {object[]} props.jobs Rows to show (the current page in server mode).
 * @param {(job: object) => void} props.onView Opens a job's detail view.
 * @param {((job: object) => boolean)|null} [props.preFilter] Extra client-side filter.
 * @param {(rows: object[]) => void} [props.onFilteredChange] Receives the filtered rows.
 * @param {(rows: object[]) => void} [props.onBaseFilteredChange] Client mode: receives the
 *   rows passing every table filter except `preFilter`.
 */
export default function JobsTable({
  jobs,
  onView,
  preFilter = null,
  loading = false,
  emptyMessage = "No jobs match your filters.",
  minWidth = 1180,
  onFilteredChange = null,
  pageSize = DEFAULT_DISPLAY_PAGE_SIZE,
  urlState = false,
  // Server mode (the Harvested Jobs page): `jobs` is just the current server
  // page — filtering/sorting/pagination happen in the backend. The table emits
  // its filter/sort/page state via onParamsChange (as GET /jobs query params)
  // instead of filtering in-memory, dropdown options come from `facets`
  // (GET /jobs/facets, whole-dataset distincts), and the footer counts against
  // `serverTotal`. Client mode (RunDetailView) is unchanged.
  serverMode = false,
  facets = null,
  serverTotal = 0,
  onParamsChange = null,
  serverExtraParams = null,
  // Client mode only: the parent has stamped `hasResdex` on its rows (from
  // GET /jobs?contact=resdex), so the Contact filter can offer the Resdex group.
  resdexAvailable = false,
  // Pins the Source filter to one source (the Demand jobs page: "Demand") — the
  // dropdown offers only that source.
  lockedSource = "",
  // My Workspace: drop Contact / Source / Posted date / Action, freeze Mobile on
  // horizontal scroll, and show the latest call's outcome + comments beside it so
  // the caller needn't open each job to see how their calls went.
  workspace = false,
  // Called after an in-place change that moves a row between the page's stat-card
  // buckets (unassign/assign, a call logged/edited/deleted) so the parent can
  // refetch its counts and rows — otherwise the cards drift from the table.
  onDataChanged = null,
  // Client mode only: receives the rows passing every table filter except
  // `preFilter` (fires only when that set changes). Unused in server mode.
  onBaseFilteredChange = null,
  // My Workspace: called with the lead after a row's "Convert" succeeds (the row
  // leaves the table at once; the parent refetches and updates its Active Leads count).
  onConverted = null,
}) {
  // When `urlState`, the filter/search/sort/page state is mirrored to the URL
  // query string (so /jobs?company=…&page=2 is shareable and survives a refresh).
  // Initialised from the URL on mount; written back on change. Non-urlState
  // instances (e.g. the per-run table) keep purely-local state, unchanged.
  const [searchParams, setSearchParams] = useSearchParams();
  const [filters, setFilters] = useState(() =>
    urlState
      ? {
          source: searchParams.get("source") || "all",
          company: searchParams.get("company") || "all",
          contact: (searchParams.get("contact") || "").split(",").filter(Boolean),
          job: searchParams.get("job") || "all",
          poc: searchParams.get("poc") || "all",
          size: searchParams.get("size") || "all",
          country: searchParams.get("country") || "all",
          companyCountry: searchParams.get("companyCountry") || "all",
          jobType: searchParams.get("jobType") || "all",
          review: searchParams.get("review") || "all",
        }
      : { source: lockedSource || "all", company: "all", contact: [], job: "all", poc: "all", size: "all", country: "all", companyCountry: "all", jobType: "all", review: "all" }
  );
  const [query, setQuery] = useState(() => (urlState ? searchParams.get("q") || "" : ""));
  const [sort, setSort] = useState(() =>
    urlState
      ? { col: searchParams.get("sort") || "posted", dir: searchParams.get("dir") || "desc" }
      : { col: "posted", dir: "desc" }
  );
  const [page, setPage] = useState(() =>
    urlState ? Math.max(1, parseInt(searchParams.get("page") || "1", 10) || 1) : 1
  );

  // Outreach modals + the per-row "no data on this channel" inline message.
  // emailModal carries follow-up context: { job, followup, parentOutreachId }.
  const [emailModal, setEmailModal] = useState(null);
  const [linkedinModalJob, setLinkedinModalJob] = useState(null);
  const [noDataMsg, setNoDataMsg] = useState(null); // { jobId, text }
  // DB-backed "already contacted" state per job id: { [jobId]: { email?, linkedin? } }.
  // Fetched for the visible page rows so a sent recruiter shows a green icon that
  // survives refresh; clicking a sent email icon opens the follow-up composer.
  const [outreachStatus, setOutreachStatus] = useState({});
  // Latest phone-call verification per job id, from the server (shared with the
  // tenant team — see PhoneVerify.jsx). Fetched for the visible rows below.
  const [phoneVerify, setPhoneVerify] = useState({});
  // Flags logged calls put on a number (invalid / do-not-call / warm), by number.
  const [phoneFlags, setPhoneFlags] = useState({});
  // Earlier calls to a number on ANY job (every caller's), by number — the POC
  // "Contacted" badge: { calls, jobs, latest } from /phone-verifications/latest `contacts`.
  const [phoneContacts, setPhoneContacts] = useState({});
  const [phoneModal, setPhoneModal] = useState(null); // { job, phone (as shown), rowPhone (as fetched), phoneSource, pocName, pocKind, email }
  // Logs a call for the modal's job + number. Rejects on failure so the modal
  // can show the error and stay open.
  const savePhoneResult = useCallback(async (modal, call) => {
    const view = await logPhoneCall(modal.job.id, { ...call, phone_source: modal.phoneSource, contact_name: modal.pocName });
    setPhoneVerify((prev) => ({ ...prev, [modal.job.id]: callFromView(view) }));
    if (view?.flags) setPhoneFlags((prev) => ({ ...prev, [modal.rowPhone]: view.flags }));
    // Logging a call on an unassigned job self-assigns it to the caller server-side —
    // show that chip now (use the server's assigned_to when it sends one).
    const me = view?.assigned_to || (view?.called_by?.email
      ? { email: view.called_by.email, name: view.called_by.name, assigned_at: view.called_at } : null);
    if (me) {
      setAssignOverrides((prev) => {
        const current = modal.job.id in prev ? prev[modal.job.id] : modal.job.assignedTo;
        return current ? prev : { ...prev, [modal.job.id]: me };
      });
    }
    // The server also claimed the contact's unassigned sibling jobs (same number +
    // company) — show those chips on the visible rows too, until the next fetch.
    const sibKey = phoneKey(modal.rowPhone);
    const sibCo = (modal.job.company || "").trim().toLowerCase();
    if (me && view?.claimed_siblings > 0 && sibKey && sibCo && sibCo !== "—") {
      const key = sibKey;
      const co = sibCo;
      setAssignOverrides((prev) => {
        const next = { ...prev };
        (jobs || []).forEach((j) => {
          if (j.id === modal.job.id || (j.id in prev ? prev[j.id] : j.assignedTo)) return;
          if ((j.company || "").trim().toLowerCase() === co && phoneKey(jobContact(j).phone) === key) next[j.id] = me;
        });
        return next;
      });
    }
    // Language barrier + "Reassign recruiter" released the caller's lock server-side.
    if (call.outcome === "language_barrier" && call.details?.reassign) {
      setAssignOverrides((prev) => ({ ...prev, [modal.job.id]: null }));
    }
  }, [jobs]);
  // "Assign to me": the logged-in user, the open modal, and assignments changed
  // in this session (overlaid on the server's row.assignedTo until the next fetch).
  const myEmail = useCurrentUserEmail();
  const { isAdmin, canViewPhoneLogs, features } = useTenant();
  const [assignModalJob, setAssignModalJob] = useState(null);
  // Admin "Assign to BL" on LinkedIn Feed rows — on while feed round-robin is off
  // (/auth/me tenant.features.feedAdminAssign; the endpoint enforces it too).
  const feedAdminAssign = isAdmin && features.feedAdminAssign === true;
  const [assignLeadJob, setAssignLeadJob] = useState(null);
  // Admin "Reject" / "Restore" on LinkedIn Feed rows (after review). The lead is kept
  // but hidden from the list; a row rejected here stays (dimmed, with Undo) until
  // the next refetch. Overrides: { [jobId]: true (rejected) | false (restored) }.
  const [rejectOverrides, setRejectOverrides] = useState({});
  const [rejectError, setRejectError] = useState(null); // { jobId, text }
  const isRejected = (j) => (j.id in rejectOverrides ? rejectOverrides[j.id] : !!j.rejected);
  const setLeadRejected = useCallback(async (j, reject) => {
    setRejectError(null);
    try {
      await (reject ? rejectFeedLead(j.id) : restoreFeedLead(j.id));
      setRejectOverrides((prev) => ({ ...prev, [j.id]: reject }));
    } catch (err) {
      setRejectError({ jobId: j.id, text: err?.message || `Couldn't ${reject ? "reject" : "restore"} this lead.` });
    }
  }, []);
  useEffect(() => { setRejectOverrides({}); }, [jobs]);
  const [assignOverrides, setAssignOverrides] = useState({}); // { [jobId]: assignedTo | null }
  const assignedOf = (j) => (j.id in assignOverrides ? assignOverrides[j.id] : j.assignedTo);
  // My Workspace "Convert": the row being converted ({ job, pocName }) and the ids
  // converted on this page — hidden at once, before the parent's refetch lands.
  const [convertModal, setConvertModal] = useState(null);
  const [convertedIds, setConvertedIds] = useState(() => new Set());
  const hiddenInWorkspace = (j) => assignOverrides[j.id] === null || convertedIds.has(j.id);
  // Fresh rows carry the server's assignedTo — drop the session overlay so a
  // stale override never masks a newer server state.
  useEffect(() => { setAssignOverrides({}); }, [jobs]);

  // Unassign from the table: the assignee (My Workspace) or an admin (any job).
  // In My Workspace the released row leaves the list; elsewhere it shows "Self-assign".
  const [releaseError, setReleaseError] = useState(null); // { jobId, text }
  const releaseJob = useCallback(async (j, ownerName) => {
    const who = ownerName ? ` from ${ownerName}` : "";
    if (!window.confirm(`Unassign "${j.title}"${who}? It goes back to the unassigned pool.`)) return;
    setReleaseError(null);
    try {
      await unassignJob(j.id);
      setAssignOverrides((prev) => ({ ...prev, [j.id]: null }));
      onDataChanged?.();
    } catch (err) {
      setReleaseError({ jobId: j.id, text: err?.message || "Couldn't unassign this job." });
    }
  }, [onDataChanged]);
  const noDataTimer = useRef(null);
  const showRowMsg = useCallback((jobId, text) => {
    setNoDataMsg({ jobId, text });
    if (noDataTimer.current) clearTimeout(noDataTimer.current);
    noDataTimer.current = setTimeout(() => setNoDataMsg(null), 3000);
  }, []);
  const showNoData = useCallback((jobId, channel) => showRowMsg(jobId, `No ${channel} available`), [showRowMsg]);
  useEffect(() => () => { if (noDataTimer.current) clearTimeout(noDataTimer.current); }, []);

  // Server mode gets its dropdown options from GET /jobs/facets (they must span
  // the whole dataset, not just the loaded page); client mode derives them from
  // the fully-loaded rows as before.
  const companies = useMemo(
    () => (serverMode ? (facets?.companies || []) : Array.from(new Set(jobs.map((j) => j.company))).sort()),
    [serverMode, facets, jobs]
  );
  const jobTitles = useMemo(
    () => (serverMode ? (facets?.job_titles || []) : Array.from(new Set(jobs.map((j) => j.title))).sort()),
    [serverMode, facets, jobs]
  );
  // The POC shown in the table (poster, else the Company-tagged contact) for
  // every source — from the loaded rows (client mode) or the backend's POC
  // facet, which uses the same rule (poc_name_expr, server mode).
  const pocNames = useMemo(
    () => (serverMode
      ? (facets?.poc_names || [])
      : Array.from(new Set(jobs.map((j) => jobContact(j).pocName).filter(Boolean))).sort()),
    [serverMode, facets, jobs]
  );
  // Source options: the sources actually present in the loaded rows (client
  // mode); server mode has no source facet, so it lists the known sources —
  // GET /jobs' `source` param matches case-insensitively. A deep-linked value
  // that isn't in the list is kept so the select never shows a stale "All".
  const sourceOptions = useMemo(() => {
    if (lockedSource) return [{ value: lockedSource, label: lockedSource }];
    const list = serverMode
      ? [...SOURCE_ORDER]
      : sortSources(Array.from(new Set(jobs.map((j) => jobContact(j).source).filter((s) => s && s !== "—"))));
    if (filters.source !== "all" && !list.includes(filters.source)) list.push(filters.source);
    return [{ value: "all", label: "All sources" }, ...list.map((s) => ({ value: s, label: s }))];
  }, [serverMode, jobs, filters.source, lockedSource]);
  // Job-location country and company-HQ country dropdown options — whole-dataset
  // facets in server mode, distinct-from-loaded-rows in client mode (Run Detail).
  const countries = useMemo(
    () => (serverMode ? (facets?.countries || []) : Array.from(new Set(jobs.map((j) => j.country).filter(Boolean))).sort()),
    [serverMode, facets, jobs]
  );
  const companyCountries = useMemo(
    () => (serverMode ? (facets?.company_countries || []) : Array.from(new Set(jobs.map((j) => j.companyCountry).filter(Boolean))).sort()),
    [serverMode, facets, jobs]
  );

  // Client mode: rows passing every table filter (source/company/job/POC/country/
  // size/job type/contact/search) but NOT the parent's `preFilter`, unsorted. The
  // parent gets these via onBaseFilteredChange so its bucket cards can count under
  // the table's filters (each card == rows shown when it is clicked). Server mode:
  // null — rows arrive already filtered by the backend.
  const baseFiltered = useMemo(() => {
    if (serverMode) return null;
    return jobs.filter((j) => {
      const c = jobContact(j);
      if (filters.source !== "all" && c.source !== filters.source) return false;
      if (filters.company !== "all" && j.company !== filters.company) return false;
      if (filters.job !== "all" && j.title !== filters.job) return false;
      if (filters.poc !== "all" && c.pocName !== filters.poc) return false;
      if (filters.country !== "all" && j.country !== filters.country) return false;
      if (filters.companyCountry !== "all" && j.companyCountry !== filters.companyCountry) return false;
      // Company-size is a display-only filter over the captured band's tier.
      // "unknown" matches rows with no detected size; a named tier matches exactly.
      if (filters.size && filters.size !== "all") {
        const tier = j.companySizeTier || "";
        if (filters.size === "unknown" ? tier !== "" : tier !== filters.size) return false;
      }
      if (filters.jobType && filters.jobType !== "all") {
        const want = filters.jobType === "not_specified" ? "" : filters.jobType;
        if ((j.jobTypeClass || "") !== want) return false;
      }
      if (filters.review === "flagged" && j.passedFilter !== false) return false;
      if (filters.review === "qualified" && j.passedFilter === false) return false;
      if (FEED_STATUSES[filters.review] && j.feedStatus !== filters.review) return false;
      if ((filters.review === "rejected") !== !!j.rejected) return false;  // hidden unless asked for
      if (!jobMatchesContact(j, filters.contact)) return false;
      if (query.trim()) {
        const q = query.toLowerCase();
        const hay = [j.title, j.company, c.source, c.pocName, ...c.emailParts.map((p) => p.val), ...c.phoneParts.map((p) => p.val)];
        if (!hay.join(" ").toLowerCase().includes(q)) return false;
      }
      return true;
    });
  }, [serverMode, jobs, filters, query]);

  useEffect(() => {
    if (baseFiltered && onBaseFilteredChange) onBaseFilteredChange(baseFiltered);
  }, [baseFiltered, onBaseFilteredChange]);

  const filtered = useMemo(() => {
    // Server mode: rows arrive already filtered/sorted/paginated by the backend.
    if (serverMode) return jobs;
    const rows = preFilter ? baseFiltered.filter(preFilter) : baseFiltered;
    const dir = sort.dir === "asc" ? 1 : -1;
    return [...rows].sort((a, b) => {
      switch (sort.col) {
        case "title": return a.title.localeCompare(b.title) * dir;
        case "company": return a.company.localeCompare(b.company) * dir;
        case "poc": return jobContact(a).pocName.localeCompare(jobContact(b).pocName) * dir;
        case "source": return jobContact(a).source.localeCompare(jobContact(b).source) * dir;
        case "posted": return a.postedDate.localeCompare(b.postedDate) * dir;
        default: return 0;
      }
    });
  }, [serverMode, jobs, baseFiltered, sort, preFilter]);

  useEffect(() => { if (onFilteredChange) onFilteredChange(filtered); }, [filtered, onFilteredChange]);

  // Reset to the first display page whenever the filtered result changes shape
  // (new load, filter, search, sort, or a page-size change) so the user is
  // never stranded on an out-of-range page. Client mode only — in server mode
  // `jobs` changes after every fetch, so this would bounce the page back to 1
  // (and re-fetch) each time; the param-emission effect below owns the reset.
  useEffect(() => {
    if (!serverMode) setPage(1);
  }, [serverMode, filters, query, sort, preFilter, jobs, pageSize]);

  // Debounced free-text search — the input stays immediate, but server fetches
  // wait 350 ms after the last keystroke. Harmless (unused) in client mode.
  const [debouncedQuery, setDebouncedQuery] = useState(query);
  useEffect(() => {
    const t = setTimeout(() => setDebouncedQuery(query), 350);
    return () => clearTimeout(t);
  }, [query]);

  // Server mode: emit the current filter/sort/page state as GET /jobs params.
  // On a filter/sort/size change while past page 1, reset to page 1 FIRST and
  // let the effect re-run — so each state change produces exactly one fetch.
  const serverParamsSig = JSON.stringify({
    filters, q: debouncedQuery.trim(), sort, pageSize, extra: serverExtraParams || null,
  });
  const sigRef = useRef(serverParamsSig);
  useEffect(() => {
    if (!serverMode || !onParamsChange) return;
    if (sigRef.current !== serverParamsSig) {
      sigRef.current = serverParamsSig;
      if (page !== 1) { setPage(1); return; }
    }
    const sortByMap = { title: "job_title", company: "company", poc: "job_poster_name", source: "source", posted: "posted_date" };
    onParamsChange({
      page,
      page_size: pageSize,
      sort_by: sortByMap[sort.col] || "posted_date",
      sort_order: sort.dir === "asc" ? "asc" : "desc",
      keyword: debouncedQuery.trim(),
      source: filters.source !== "all" ? filters.source : "",
      company_exact: filters.company !== "all" ? filters.company : "",
      job_title: filters.job !== "all" ? filters.job : "",
      poc: filters.poc !== "all" ? filters.poc : "",
      size_tier: filters.size && filters.size !== "all" ? filters.size : "",
      country: filters.country !== "all" ? filters.country : "",
      company_country: filters.companyCountry !== "all" ? filters.companyCountry : "",
      job_type: filters.jobType && filters.jobType !== "all" ? filters.jobType : "",
      review: filters.review && filters.review !== "all" ? filters.review : "",
      contact: filters.contact.join(","),
      ...(serverExtraParams || {}),
    });
    // The emitted params are fully captured by serverParamsSig + page; listing
    // the individual pieces here would only duplicate the signature.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverMode, onParamsChange, serverParamsSig, page]);

  // Server mode: if a deep-linked page is out of range for the (possibly
  // filtered) result set, the backend returns an empty page — snap back to 1.
  useEffect(() => {
    if (serverMode && !loading && jobs.length === 0 && serverTotal > 0 && page > 1) setPage(1);
  }, [serverMode, loading, jobs, serverTotal, page]);

  // Mirror the current filter/search/sort/page to the URL query string (only for
  // the URL-synced instance). Uses replace so it doesn't spam the history stack.
  useEffect(() => {
    if (!urlState) return;
    const sp = new URLSearchParams();
    if (filters.source !== "all") sp.set("source", filters.source);
    if (filters.company !== "all") sp.set("company", filters.company);
    if (filters.contact.length) sp.set("contact", filters.contact.join(","));
    if (filters.job !== "all") sp.set("job", filters.job);
    if (filters.poc !== "all") sp.set("poc", filters.poc);
    if (filters.size && filters.size !== "all") sp.set("size", filters.size);
    if (filters.country !== "all") sp.set("country", filters.country);
    if (filters.companyCountry !== "all") sp.set("companyCountry", filters.companyCountry);
    if (filters.jobType && filters.jobType !== "all") sp.set("jobType", filters.jobType);
    if (filters.review && filters.review !== "all") sp.set("review", filters.review);
    if (query.trim()) sp.set("q", query.trim());
    if (sort.col !== "posted" || sort.dir !== "desc") { sp.set("sort", sort.col); sp.set("dir", sort.dir); }
    if (page > 1) sp.set("page", String(page));
    setSearchParams(sp, { replace: true });
  }, [urlState, filters, query, sort, page, setSearchParams]);

  // Server mode paginates against the backend's filtered total — `jobs` already
  // is the current page. Client mode slices the filtered in-memory rows.
  const effectiveTotal = serverMode ? serverTotal : filtered.length;
  const totalPages = Math.max(1, Math.ceil(effectiveTotal / pageSize));
  const currentPage = Math.min(page, totalPages);
  const pageRows = serverMode ? filtered : filtered.slice((currentPage - 1) * pageSize, currentPage * pageSize);
  // My Workspace hides a row the moment it's unassigned here (before the refetch
  // lands) — the empty state must count only the rows actually drawn.
  const visibleRowCount = workspace ? pageRows.filter((j) => !hiddenInWorkspace(j)).length : pageRows.length;

  // Fetch outreach status for just the visible rows (keeps the query small vs.
  // the whole dataset). Merged into prior results so paged-away rows stay marked.
  const pageRowIdsKey = pageRows.map((j) => j.id).join(",");
  const pagePhonesKey = [...new Set(pageRows.map((j) => jobContact(j).phone).filter(Boolean))].join(",");
  const refreshOutreachStatus = useCallback(async () => {
    const ids = pageRowIdsKey ? pageRowIdsKey.split(",") : [];
    if (!ids.length) return;
    try {
      const map = await getOutreachStatus(ids);
      setOutreachStatus((prev) => ({ ...prev, ...(map || {}) }));
    } catch {
      // best-effort — icons fall back to the default (not-sent) state
    }
  }, [pageRowIdsKey]);
  useEffect(() => { refreshOutreachStatus(); }, [refreshOutreachStatus]);

  // Latest phone-call result for the same visible rows. The response is
  // authoritative for the ids asked about: a job missing from it (no call,
  // cleared, or locked to someone else) drops any earlier entry.
  const refreshPhoneVerifications = useCallback(async () => {
    const ids = pageRowIdsKey ? pageRowIdsKey.split(",") : [];
    if (!ids.length) return;
    const phones = pagePhonesKey ? pagePhonesKey.split(",") : [];
    try {
      const res = await getPhoneVerifications(ids, phones);
      const items = (res && res.items) || {};
      const flags = (res && res.flags) || {};
      const contacts = (res && res.contacts) || {};
      setPhoneFlags((prev) => {
        const next = { ...prev };
        phones.forEach((p) => { if (flags[p]) next[p] = flags[p]; else delete next[p]; });
        return next;
      });
      setPhoneContacts((prev) => {
        const next = { ...prev };
        phones.forEach((p) => { if (contacts[p]) next[p] = contacts[p]; else delete next[p]; });
        return next;
      });
      setPhoneVerify((prev) => {
        const next = { ...prev };
        ids.forEach((id) => {
          if (items[id]) next[id] = callFromView(items[id]); else delete next[id];
        });
        return next;
      });
    } catch {
      // best-effort — rows fall back to the unverified state
    }
  }, [pageRowIdsKey, pagePhonesKey]);
  useEffect(() => { refreshPhoneVerifications(); }, [refreshPhoneVerifications]);

  // My Workspace: newest job comment (+ count) per visible row — the Comments cell
  // shows the newer of it and the latest call's remarks, else the assignment note.
  const [jobComments, setJobComments] = useState({});
  const [commentModalJob, setCommentModalJob] = useState(null);
  const refreshJobComments = useCallback(async () => {
    const ids = workspace && pageRowIdsKey ? pageRowIdsKey.split(",") : [];
    if (!ids.length) return;
    try {
      const res = await getLatestJobComments(ids);
      const items = (res && res.items) || {};
      setJobComments((prev) => {
        const next = { ...prev };
        ids.forEach((id) => { if (items[id]) next[id] = items[id]; else delete next[id]; });
        return next;
      });
    } catch {
      // best-effort — the cell falls back to call remarks / assignment note
    }
  }, [workspace, pageRowIdsKey]);
  useEffect(() => { refreshJobComments(); }, [refreshJobComments]);

  // Editing an existing call in place: load the full log row (it carries can_edit and
  // the fields the modal pre-fills), then open PhoneVerifyModal in edit mode.
  const [editCallModal, setEditCallModal] = useState(null); // { job, row }
  const [editCallError, setEditCallError] = useState(null); // { jobId, text }
  const openEditCall = useCallback(async (job, call) => {
    setEditCallError(null);
    try {
      const row = await getPhoneCallLog(call.id);
      if (row && row.can_edit === false) {
        setEditCallError({ jobId: job.id, text: "Only the caller or an admin can edit this call." });
        return;
      }
      setEditCallModal({ job, row });
    } catch (err) {
      setEditCallError({ jobId: job.id, text: err?.message || "Couldn't open this call." });
    }
  }, []);

  // Columns: Job title, Company, Company size, POC, Email, Mobile, Contact, Source,
  // Posted date, Action. My Workspace is compact (fits at 90% zoom): actions menu,
  // Job title · Company (+ size), POC (+ title), Email, Mobile (+ country), Call
  // outcome, Comments.
  const colCount = workspace ? 8 : 10;

  return (
    <>
      <div className="ha-card ha-filterbar" style={{ padding: "11px 14px", gridTemplateColumns: "repeat(5, minmax(0, 1fr))" }}>
        <Select label="Source" value={filters.source} onChange={(v) => setFilters((f) => ({ ...f, source: v }))}
          options={sourceOptions} />
        <SearchableSelect label="Company" value={filters.company} onChange={(v) => setFilters((f) => ({ ...f, company: v }))}
          options={[{ value: "all", label: "All" }, ...companies.map((c) => ({ value: c, label: c }))]}
          loading={serverMode && !facets} />
        <Select label="Company size" value={filters.size || "all"} onChange={(v) => setFilters((f) => ({ ...f, size: v }))}
          options={COMPANY_SIZE_FILTER_OPTIONS} />
        <Select label="Job type" value={filters.jobType || "all"} onChange={(v) => setFilters((f) => ({ ...f, jobType: v }))}
          options={JOB_TYPE_FILTER_OPTIONS} />
        <Select label="Review" value={filters.review || "all"} onChange={(v) => setFilters((f) => ({ ...f, review: v }))}
          options={REVIEW_FILTER_OPTIONS} />
        <SearchableSelect label="Company Location" variant="location" value={filters.companyCountry} onChange={(v) => setFilters((f) => ({ ...f, companyCountry: v }))}
          options={[{ value: "all", label: "All" }, ...companyCountries.map((c) => ({ value: c, label: c }))]}
          loading={serverMode && !facets} />
        <SearchableSelect label="Job Location" variant="location" value={filters.country} onChange={(v) => setFilters((f) => ({ ...f, country: v }))}
          options={[{ value: "all", label: "All" }, ...countries.map((c) => ({ value: c, label: c }))]}
          loading={serverMode && !facets} />
        <SearchableSelect label="Job" value={filters.job} onChange={(v) => setFilters((f) => ({ ...f, job: v }))}
          options={[{ value: "all", label: "All" }, ...jobTitles.map((t) => ({ value: t, label: t }))]}
          loading={serverMode && !facets} />
        <MultiSelect label="Contact" selected={filters.contact} onChange={(v) => setFilters((f) => ({ ...f, contact: v }))}
          options={serverMode || resdexAvailable ? CONTACT_FILTER_OPTIONS : CLIENT_CONTACT_FILTER_OPTIONS} />
        <SearchableSelect label="POC" value={filters.poc} onChange={(v) => setFilters((f) => ({ ...f, poc: v }))}
          options={[{ value: "all", label: "All" }, ...pocNames.map((p) => ({ value: p, label: p }))]}
          loading={serverMode && !facets} />
        <div className="ha-filter-search">
          <Search size={16} />
          <input className="ha-input" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search…" />
        </div>
      </div>

      <div className="ha-card" style={{ overflow: "hidden", marginTop: 10 }}>
        <div className="ha-table-scroll">
          <table className={"ha-table" + (workspace ? " ha-table-ws" : "")} style={{ minWidth }}>
            <thead className="ha-thead">
              <tr>
                {workspace ? (<>
                  {/* Compact My Workspace: ~1,160px total, so every column shows at 90% zoom. */}
                  <th className="ha-th" style={{ width: 48, minWidth: 48 }} aria-label="Actions" />
                  <th className="ha-th" style={{ width: 240, minWidth: 240 }}>
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                      <SortBtn label="Job title" col="title" sort={sort} setSort={setSort} />
                      <span aria-hidden="true">·</span>
                      <SortBtn label="Company" col="company" sort={sort} setSort={setSort} />
                    </span>
                  </th>
                  <SortHeader label="POC" col="poc" sort={sort} setSort={setSort} width={160} />
                  <PlainHeader label="Email" width={190} />
                  <th className="ha-th ha-th-pinl" style={{ width: 180, minWidth: 180 }}>Mobile</th>
                  <PlainHeader label="Call outcome" width={190} />
                  <PlainHeader label="Comments" width={150} />
                  <PlainHeader label="Action" width={120} />
                </>) : (<>
                {/* Widths rebalanced so Email gets room for a full address and the pinned
                    Contact column stays visible; contact cells ellipsize within these. */}
                <SortHeader label="Job title" col="title" sort={sort} setSort={setSort} width={220} />
                <SortHeader label="Company" col="company" sort={sort} setSort={setSort} width={160} />
                <PlainHeader label="Company size" width={130} />
                <SortHeader label="POC" col="poc" sort={sort} setSort={setSort} width={140} />
                <PlainHeader label="Email" width={230} />
                  <PlainHeader label="Mobile" width={190} />
                  <th className="ha-th ha-th-pin" style={{ textAlign: "center", width: 130, minWidth: 130 }}>Contact</th>
                  <SortHeader label="Source" col="source" sort={sort} setSort={setSort} width={100} />
                  <SortHeader label="Posted date" col="posted" sort={sort} setSort={setSort} width={120} />
                  <PlainHeader label="Action" width={150} />
                </>)}
              </tr>
            </thead>
            <tbody>
              {loading && (
                <tr><td className="ha-td" colSpan={colCount} style={{ textAlign: "center", padding: "48px 16px", color: "#94A3B8" }}>
                  Loading harvested jobs…
                </td></tr>
              )}
              {!loading && pageRows.map((j) => {
                // My Workspace lists my assigned jobs only — a row just unassigned here leaves it.
                if (workspace && hiddenInWorkspace(j)) return null;
                // One normalized contact view per row — the cells below read the
                // same values the filters, run stats and CSV export count.
                const rowContact = jobContact(j);
                const flags = phoneFlags[rowContact.phone];
                const contactSummary = phoneContacts[rowContact.phone];
                // Do-not-call / invalid numbers are hidden from everyone but admins. The
                // server already masks them; this covers a number flagged since the fetch.
                const phoneHidden = !isAdmin && (isMaskedPhone(rowContact.phone) || phoneBlocked(flags));
                const c = phoneHidden ? {
                  ...rowContact,
                  phone: maskPhone(rowContact.phone),
                  phoneParts: rowContact.phoneParts.map((p) =>
                    (p.val === rowContact.phone ? { ...p, val: maskPhone(p.val) } : p)),
                } : rowContact;
                // Assigned to someone else: the row stays visible but locked — no
                // detail, phone verification or outreach (the backend enforces it too).
                // Admins are exempt: they can open and work on any assigned job.
                const assignedTo = assignedOf(j);
                const locked = !isAdmin && isAssignedToOther(assignedTo, myEmail);
                const lockedMsg = locked ? `Assigned to ${assignedTo.name}` : "";
                // Shared by both layouts below.
                const openPhoneModal = () => setPhoneModal({ job: j, phone: c.phone, rowPhone: rowContact.phone, phoneSource: c.phoneParts[0]?.variant || "", pocName: c.pocName, pocKind: c.pocKind, email: c.email });
                const openDetail = () => onView({ mode: "view", job: { ...mapJobToDetail(j), assignedTo } });
                const ellip = workspace ? { display: "block", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis", minWidth: 0 } : null;
                const titleEl = locked ? (
                  <span title={`${lockedMsg} — only they can open it`} style={{ display: "inline-flex", alignItems: "center", gap: 6, color: C.textSoft, minWidth: 0 }}>
                    <Lock size={13} style={{ flex: "none" }} /> <span style={ellip || undefined}>{j.title}</span>
                  </span>
                ) : (
                  // A real link, so ctrl/cmd/shift/middle-click and "Open in new
                  // tab" work (a fresh tab loads /jobs/:id via GET /jobs/{id}); a
                  // plain left click stays in-app and passes the row as state.
                  <a className="ha-link" href={"/jobs/" + encodeURIComponent(j.id)}
                    title={workspace ? j.title : "View details"} style={ellip || undefined}
                    onClick={(e) => {
                      if (!isPlainLeftClick(e)) return;
                      e.preventDefault();
                      openDetail();
                    }}
                    onKeyDown={(e) => { if (e.key === " ") { e.preventDefault(); openDetail(); } }}>
                    {j.title}
                  </a>
                );
                const contacted = c.phone && hasEarlierCalls(contactSummary, j.id);
                const contactBadges = (<>
                  {contacted && <span style={{ flex: "none" }}><ContactedBadge summary={contactSummary} /></span>}
                  {/* "Not called yet" grouped by contact: the rest of this contact's jobs. */}
                  {j.siblingCount > 0 && (
                    <span className="pvm-hbadge info" style={{ flex: "none", whiteSpace: "nowrap", cursor: "default" }}
                      title={`${j.siblingCount} more not-called job${j.siblingCount > 1 ? "s" : ""} from this contact`}>
                      +{j.siblingCount} job{j.siblingCount > 1 ? "s" : ""}
                    </span>
                  )}
                </>);
                // A stored result only applies while the row still shows the same number
                // (by its trailing 10 digits — also an inherited call from another job).
                const verifyBadge = (
                  <PhoneVerifyBadge result={callForPhone(phoneVerify[j.id], c.phone)} onEdit={openPhoneModal} />
                );
                const flagTag = (
                  <PhoneFlagTag flags={flags} phone={c.phone} onRemoved={isAdmin ? refreshPhoneVerifications : undefined} />
                );
                const releaseErrorEl = releaseError && releaseError.jobId === j.id && (
                  <small style={{ display: "block", marginTop: 3, color: "#B91C1C", fontSize: 11, whiteSpace: "normal" }}>{releaseError.text}</small>
                );
                return (
                <tr key={j.id} className={"ha-row" + (locked ? " ajm-locked" : "")}
                  style={c.source === FEED_SOURCE && isRejected(j) && filters.review !== "rejected" ? { opacity: 0.55 } : undefined}>
                  {workspace ? (() => {
                    // Compact My Workspace row: two text lines per cell.
                    const pocTitle = c.pocKind === "poster" ? j.posterTitle : c.pocKind === "company" ? j.companyContactTitle : "";
                    const country = phoneCountryText(c.phone);
                    const canRelease = assignedTo && (!isAssignedToOther(assignedTo, myEmail) || isAdmin);
                    return (<>
                    <td className="ha-td">
                      {/* Same actions as before (edit call log + comments, open in a new
                          tab, unassign) behind one "⋯" menu. */}
                      <RowActionsMenu label={`Actions for ${j.title}`} items={[
                        !locked && { key: "edit", label: "Edit call log & comments", icon: Pencil, onClick: () => setCommentModalJob(j) },
                        { key: "open", label: "Open in new tab", icon: ExternalLink, href: "/jobs/" + encodeURIComponent(j.id), newTab: true },
                        canRelease && {
                          key: "unassign", label: "Unassign job", icon: UserMinus, danger: true, divider: true,
                          onClick: () => releaseJob(j, isAssignedToOther(assignedTo, myEmail) ? assignedTo.name : ""),
                        },
                      ]} />
                    </td>
                    <td className="ha-td">
                      <div className="ha-ws-line">{titleEl}</div>
                      <div className="ha-ws-line" style={{ marginTop: 3 }}>
                        <span className="ha-ws-ellip" style={{ fontSize: 12.5, color: C.text }} title={j.company}>{j.company}</span>
                        <CompanySizeCell band={j.companySize} tier={j.companySizeTier} inline />
                      </div>
                      <FlaggedNote job={j} />
                      {releaseErrorEl}
                    </td>
                    <td className="ha-td" style={{ color: C.text }}>
                      <div className="ha-ws-line" style={{ flexWrap: "wrap", rowGap: 3 }}>
                        <PocCell name={c.pocName} kind={c.pocKind} inline />
                        {contactBadges}
                      </div>
                      {c.pocName && <span className="ha-ws-sub" title={pocTitle || ""}>{pocTitle || "—"}</span>}
                    </td>
                    <td className="ha-td">
                      <DualContact parts={c.emailParts} link="mailto:" cls="ha-mail" />
                    </td>
                    <td className="ha-td ha-td-pinl" style={{ whiteSpace: "nowrap" }}>
                      {c.phone && !locked ? (<>
                        <div className="pvm-cell" style={{ gap: 6 }}>
                          <PhoneVerifyButton verified={!!callForPhone(phoneVerify[j.id], c.phone, { own: true })} onClick={openPhoneModal} />
                          <div className="pvm-val"><DualContact parts={c.phoneParts} link="tel:" cls="ha-tel" /></div>
                        </div>
                        <div className="ha-ws-line" style={{ marginTop: 3, flexWrap: "wrap", rowGap: 3 }}>
                          {country && <span style={{ fontSize: 12, color: C.textSoft }} title="From the number's dialing code">{country}</span>}
                          {verifyBadge}
                          {flagTag}
                          <ApolloPhoneChip job={j} contact={c} />
                        </div>
                      </>) : (<>
                        <DualContact parts={c.phoneParts} link="tel:" cls="ha-tel" />
                        {country && <span className="ha-ws-sub" title="From the number's dialing code">{country}</span>}
                        <ApolloPhoneChip job={j} contact={c} />
                      </>)}
                    </td>
                    <td className="ha-td">
                      {(() => {
                        const call = callForPhone(phoneVerify[j.id], c.phone);
                        return (<>
                          <CallOutcomeCell call={call} />
                          {editCallError && editCallError.jobId === j.id && (
                            <small style={{ display: "block", marginTop: 3, color: "#B91C1C", fontSize: 11 }}>{editCallError.text}</small>
                          )}
                        </>);
                      })()}
                    </td>
                    <td className="ha-td">
                      <WorkspaceCommentCell
                        picked={pickWorkspaceComment({
                          call: callForPhone(phoneVerify[j.id], c.phone),
                          comment: jobComments[j.id]?.latest,
                          note: assignedTo?.note,
                        })}
                      />
                    </td>
                    <td className="ha-td">
                      {/* Convert to an active lead (demand count + due date) — moves the
                          job from My Workspace to the Active Leads page. */}
                      {!locked && (
                        <button type="button" className="ha-convert-btn"
                          title="Convert to an active lead — add its demand count and due date"
                          onClick={() => setConvertModal({ job: j, pocName: c.pocName })}>
                          <TrendingUp size={13} /> Convert
                        </button>
                      )}
                    </td>
                  </>);
                  })() : (<>
                  <td className="ha-td">{titleEl}</td>
                  <td className="ha-td" style={{ color: C.text }}>{j.company}</td>
                  <td className="ha-td">
                    <CompanySizeCell band={j.companySize} tier={j.companySizeTier} />
                    <FlaggedNote job={j} />
                  </td>
                  <td className="ha-td" style={{ color: C.text }}>
                    {contacted || j.siblingCount > 0 ? (
                      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                        <PocCell name={c.pocName} kind={c.pocKind} />
                        {contactBadges}
                      </div>
                    ) : <PocCell name={c.pocName} kind={c.pocKind} />}
                  </td>
                  <td className="ha-td">
                    <DualContact parts={c.emailParts} link="mailto:" cls="ha-mail" />
                  </td>
                  <td className="ha-td" style={{ whiteSpace: "nowrap" }}>
                    {c.phone && !locked ? (
                      <div className="pvm-cell">
                        <PhoneVerifyButton verified={!!callForPhone(phoneVerify[j.id], c.phone, { own: true })} onClick={openPhoneModal} />
                        <div className="pvm-val"><DualContact parts={c.phoneParts} link="tel:" cls="ha-tel" /></div>
                        {verifyBadge}
                        {flagTag}
                        <ApolloPhoneChip job={j} contact={c} />
                      </div>
                    ) : (
                      <>
                        <DualContact parts={c.phoneParts} link="tel:" cls="ha-tel" />
                        <ApolloPhoneChip job={j} contact={c} />
                      </>
                    )}
                  </td>
                  <td className="ha-td ha-td-pin">
                    <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 4 }}>
                      {locked ? (
                        <div style={{ display: "flex", gap: 8, justifyContent: "center" }}>
                          {[["WhatsApp", WhatsAppIcon], ["Email", Mail], ["LinkedIn", LinkedInIcon]].map(([title, glyph]) => (
                            <ContactActionBtn key={title} glyph={glyph} title={`${title} — ${lockedMsg}`} available={false}
                              onClick={() => showRowMsg(j.id, lockedMsg)} />
                          ))}
                        </div>
                      ) : (
                      <div style={{ display: "flex", gap: 8, justifyContent: "center" }}>
                        {/* Demand Search jobs are never contacted: their contact
                            data shows in the columns, the actions stay inert. */}
                        {c.source === "Demand" ? (
                          <>
                            <ContactActionBtn glyph={WhatsAppIcon} title="WhatsApp" disabledTitle={NO_OUTREACH_TITLE} />
                            <ContactActionBtn glyph={Mail} title="Email" disabledTitle={NO_OUTREACH_TITLE} />
                            <ContactActionBtn glyph={LinkedInIcon} title="LinkedIn" disabledTitle={NO_OUTREACH_TITLE} />
                          </>
                        ) : (<>
                        {/* WhatsApp is a plain wa.me link to whatever number the
                            Mobile cell shows (incl. a Company-tagged one), matching
                            the run view's phone/WhatsApp count. */}
                        {phoneHidden || phoneBlocked(flags) ? (
                          <ContactActionBtn glyph={WhatsAppIcon} title="WhatsApp"
                            disabledTitle={flags?.dnc ? "Do not contact — asked on a logged call" : flags?.invalid ? "Number marked invalid on a logged call" : "Number hidden — do-not-call or invalid"} />
                        ) : (
                          <ContactActionBtn glyph={WhatsAppIcon} title="WhatsApp" available={!!c.phone}
                            href={whatsAppHref(c.phone)}
                            onClick={() => showNoData(j.id, "WhatsApp")} />
                        )}
                        {(() => {
                          const st = outreachStatus[j.id] || {};
                          const emailSent = !!st.email;
                          const liSent = !!st.linkedin;
                          const emailSentTitle = emailSent
                            ? `Email sent${st.email.followup_count ? ` (+${st.email.followup_count} follow-up${st.email.followup_count > 1 ? "s" : ""})` : ""} — click to follow up`
                            : undefined;
                          // The composer stays gated on the poster/recruiter email
                          // (j.email) — outreach recipients are unchanged. A row whose
                          // only email is the Company-tagged one says so explicitly.
                          return (
                            <>
                              <ContactActionBtn glyph={Mail} title="Email" available={!!j.email}
                                sent={emailSent} sentTitle={emailSentTitle}
                                onClick={() =>
                                  emailSent
                                    ? setEmailModal({ job: j, followup: true, parentOutreachId: st.email.outreach_id })
                                    : j.email
                                      ? setEmailModal({ job: j, followup: false })
                                      : showNoData(j.id, c.email ? "poster email" : "email")
                                } />
                              <ContactActionBtn glyph={LinkedInIcon} title="LinkedIn" available={!!j.linkedin}
                                sent={liSent} sentTitle={liSent ? "LinkedIn message sent" : undefined}
                                onClick={() => (j.linkedin ? setLinkedinModalJob(j) : showNoData(j.id, "LinkedIn"))} />
                            </>
                          );
                        })()}
                        </>)}
                      </div>
                      )}
                      {noDataMsg && noDataMsg.jobId === j.id && (
                        <small style={{ color: "#B91C1C", fontSize: 11, whiteSpace: "nowrap" }}>
                          {noDataMsg.text}
                        </small>
                      )}
                    </div>
                  </td>
                  <td className="ha-td"><SourceChip source={c.source} /></td>
                  <td className="ha-td" style={{ whiteSpace: "nowrap", color: C.textSoft }}>{j.postedDate || "—"}</td>
                  <td className="ha-td ajm-action">
                    <AssignCell assignedTo={assignedTo} myEmail={myEmail} isAdmin={isAdmin} onOpen={() => setAssignModalJob(j)}
                      onRelease={isAdmin && assignedTo ? () => releaseJob(j, assignedTo.name) : undefined}
                      onAssignToLead={feedAdminAssign && c.source === FEED_SOURCE ? () => setAssignLeadJob(j) : undefined} />
                    {isAdmin && c.source === FEED_SOURCE && (
                      <div style={{ marginTop: 6 }}>
                        {isRejected(j) ? (
                          <span style={{ fontSize: 11.5, color: "#B91C1C", fontWeight: 600 }}>
                            Rejected{" · "}
                            <button type="button" className="ajm-link" onClick={() => setLeadRejected(j, false)}
                              title="Show this lead in Harvested Jobs again">{filters.review === "rejected" ? "Restore" : "Undo"}</button>
                          </span>
                        ) : (
                          <button type="button" className="ajm-link danger" onClick={() => setLeadRejected(j, true)}
                            title="Reject this LinkedIn Feed lead after review. It is kept but hidden from Harvested Jobs; the Review filter's “Rejected by admin” shows it again.">Reject</button>
                        )}
                      </div>
                    )}
                    {rejectError?.jobId === j.id && (
                      <div style={{ marginTop: 4, fontSize: 11.5, color: "#B91C1C" }}>{rejectError.text}</div>
                    )}
                    {releaseErrorEl}
                  </td>
                  </>)}
                </tr>
                );
              })}
              {!loading && visibleRowCount === 0 && (
                <tr><td className="ha-td" colSpan={colCount} style={{ textAlign: "center", padding: "48px 16px", color: "#94A3B8" }}>
                  {emptyMessage}
                </td></tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      {!loading && effectiveTotal > pageSize && (
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 12, marginTop: 12, padding: "0 4px", fontSize: 13, color: C.textSoft }}>
          <span>
            Showing {(currentPage - 1) * pageSize + 1}–{Math.min(currentPage * pageSize, effectiveTotal)} of {effectiveTotal}
          </span>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <button className="ha-btn ha-btn-secondary" disabled={currentPage <= 1} onClick={() => setPage(Math.max(1, currentPage - 1))}>Prev</button>
            <span>Page {currentPage} of {totalPages}</span>
            <button className="ha-btn ha-btn-secondary" disabled={currentPage >= totalPages} onClick={() => setPage(Math.min(totalPages, currentPage + 1))}>Next</button>
          </div>
        </div>
      )}

      {emailModal && (
        <EmailComposeModal
          job={emailModal.job}
          followup={emailModal.followup}
          parentOutreachId={emailModal.parentOutreachId}
          onClose={() => setEmailModal(null)}
          onSent={refreshOutreachStatus}
        />
      )}
      <PhoneVerifyStyles />
      <AssignJobStyles />
      {assignModalJob && (
        <AssignJobModal
          job={assignModalJob}
          assignedTo={assignedOf(assignModalJob)}
          onChange={(next) => { setAssignOverrides((prev) => ({ ...prev, [assignModalJob.id]: next })); onDataChanged?.(); }}
          onClose={() => setAssignModalJob(null)}
        />
      )}
      {assignLeadJob && (
        <AssignToLeadModal
          job={assignLeadJob}
          assignedTo={assignedOf(assignLeadJob)}
          onChange={(next) => { setAssignOverrides((prev) => ({ ...prev, [assignLeadJob.id]: next })); onDataChanged?.(); }}
          onClose={() => setAssignLeadJob(null)}
        />
      )}
      {workspace && <JobCommentStyles />}
      {convertModal && (
        <ConvertLeadModal
          job={convertModal.job}
          pocName={convertModal.pocName}
          onClose={() => setConvertModal(null)}
          onConverted={(lead) => {
            const id = convertModal.job.id;
            setConvertedIds((prev) => new Set(prev).add(id));
            setConvertModal(null);
            onConverted?.(lead, convertModal.job);
            onDataChanged?.();
          }}
        />
      )}
      {commentModalJob && (
        <JobCommentModal
          job={commentModalJob}
          call={(() => {
            const cj = commentModalJob;
            const call = callForPhone(phoneVerify[cj.id], jobContact(cj).phone);
            return call ? { ...call, label: callLabel(call.status, call.outcome) } : null;
          })()}
          onEditCall={canViewPhoneLogs ? () => {
            const cj = commentModalJob;
            const call = callForPhone(phoneVerify[cj.id], jobContact(cj).phone);
            setCommentModalJob(null);
            if (call?.id) openEditCall(cj, call);
          } : undefined}
          onDeleteCall={isAdmin ? async () => {
            const cj = commentModalJob;
            const call = callForPhone(phoneVerify[cj.id], jobContact(cj).phone);
            if (!call?.id || !window.confirm("Delete this call log? It is removed from Phone logs and the job's history, and any flag it alone set on the number (invalid, do-not-call, warm) is lifted.")) return;
            await deletePhoneCallLog(call.id);
            setCommentModalJob(null);
            refreshPhoneVerifications();
            onDataChanged?.();
          } : undefined}
          onChanged={refreshJobComments}
          onClose={() => setCommentModalJob(null)}
        />
      )}
      {editCallModal && (
        <PhoneVerifyModal
          key={editCallModal.row.id}
          editCall={editCallModal.row}
          jobId={editCallModal.job.id}
          phone={editCallModal.row.phone}
          pocName={editCallModal.row.contact_name}
          company={editCallModal.job.company}
          onSave={async () => { refreshPhoneVerifications(); onDataChanged?.(); }}
          onClose={() => setEditCallModal(null)}
        />
      )}
      {phoneModal && (
        <PhoneVerifyModal
          phone={phoneModal.phone}
          jobId={phoneModal.job.id}
          pocName={phoneModal.pocName}
          pocTitle={phoneModal.pocKind === "poster" ? phoneModal.job.posterTitle : ""}
          email={phoneModal.email}
          company={phoneModal.job.company}
          latest={callForPhone(phoneVerify[phoneModal.job.id], phoneModal.phone, { own: true })}
          onSave={async (result) => {
            await savePhoneResult(phoneModal, result);
            // The call may now stand for this contact's other jobs on the page too.
            refreshPhoneVerifications();
            onDataChanged?.();
          }}
          onClose={() => setPhoneModal(null)}
        />
      )}
      {linkedinModalJob && (
        <LinkedInMessageModal
          job={linkedinModalJob}
          onClose={() => setLinkedinModalJob(null)}
          onLogged={refreshOutreachStatus}
        />
      )}
    </>
  );
}
