import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useNavigate } from "react-router-dom";
import { ChevronDown, ChevronRight, ExternalLink, Lock, Pencil, RefreshCw, Search, Trash2, X } from "lucide-react";
import { getPhoneLogs, getPhoneInventory, getAssignedJobs, exportPhoneLogsXlsx, getPhoneLogAssignees, getPhoneLogContacts, deletePhoneCallLog } from "../api";
import { useTenant } from "../TenantContext";
import { C } from "../theme";
import { StatCard, Select, PlainHeader } from "../components/ui";
import ExportButton from "../components/ExportButton";
import PhoneVerifyModal, { PHONE_STATUSES, OUTCOME_OPTIONS, outcomeInfo, outcomeDetailText } from "../components/PhoneVerify";
import { ContactTimeline, callLabel, callTone, shortDate } from "../components/ContactHistory";
import { downloadCsv, downloadJson, saveBlob, fetchAllPages } from "../lib/csv";
import { getCached, setCached } from "../lib/pageCache";
import { linkProps, rowNav, OpenInNewTab } from "../lib/openLink";
import LogCallShield from "../components/LogCallShield";
import { SOURCE_ORDER } from "../lib/jobsData";

/* Phone logs (admins + Business Leads): admins see every call logged in
 * the tenant, including jobs self-assigned by someone else, and can narrow it to one
 * business lead (the Assignee filter, GET /phone-verifications/assignees); a business
 * lead sees only their own calls (the backend forces scope "own" and 403s the admin-only
 * drill-downs, so those tiles aren't clickable for them). The route sits behind
 * PhoneLogsGate; the backend 403s everyone else. Filters and paging run
 * server-side; the tiles ignore the status filter so the split stays visible.
 * Date range (DateRangeFilter): a preset or From / To local days, sent as date_from /
 * date_to + tz_offset_min. Every tile, every view and every export follows it (Total
 * contacts = numbers added in the range); the page re-fetches quietly every minute.
 * The tiles double as view switches: the call tiles show the call log (filtered by
 * status), "Total phones" lists every number held (/logs/phones) and
 * "Self-assigned jobs" lists every assigned job, called or not (/logs/assigned-jobs).
 * "Export" (CSV / Excel / JSON, the Harvested Jobs button) saves whichever list is on
 * screen: every page, with its filters. Each view builds { name, sheet, head, rows };
 * Excel goes through POST /phone-verifications/logs/xlsx with those same rows.
 *
 * Per-contact history: the call log has a "Calls | By contact" toggle. "By contact"
 * (GET /phone-verifications/logs/contacts) is one row per number — the same filters pick
 * the numbers, but each row counts every teammate's calls to it; expanding a row shows
 * the timeline (ContactTimeline). A call row placed to a number that had an earlier call
 * on a different job carries a repeat tag (`row.repeat`, server-computed). Admins also
 * get a "Repeat calls" tile: calls placed inside a not-interested contact's revisit window. */

const PAGE_SIZE = 50;
const STATUS_OPTIONS = [
  { value: "", label: "All statuses" },
  { value: "answered", label: "Answered" },
  { value: "unanswered", label: "Unanswered" },
];
// The called job's source: the Harvested jobs Source filter's list (SOURCE_ORDER) minus
// Dice and Demand. The backend applies GET /jobs' own source predicate.
const HIDDEN_SOURCES = ["Dice", "Demand"];
const SOURCE_OPTIONS = [
  { value: "", label: "All sources" },
  ...SOURCE_ORDER.filter((s) => !HIDDEN_SOURCES.includes(s)).map((s) => ({ value: s, label: s })),
];
/* Date range: `from` / `to` are LOCAL calendar days ("YYYY-MM-DD", both inclusive; ""
 * = open end). The API gets them as date_from / date_to + tz_offset_min, so every view,
 * every tile and every export covers exactly the picked days. */
const pad2 = (n) => String(n).padStart(2, "0");
/** A Date as local "YYYY-MM-DD". */
const ymd = (d) => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
/** The local day `n` days before today, as "YYYY-MM-DD". */
const daysAgo = (n) => { const d = new Date(); d.setDate(d.getDate() - n); return ymd(d); };
const DATE_PRESETS = [
  { value: "today", label: "Today", range: () => [daysAgo(0), daysAgo(0)] },
  { value: "yesterday", label: "Yesterday", range: () => [daysAgo(1), daysAgo(1)] },
  { value: "7", label: "Last 7 days", range: () => [daysAgo(6), daysAgo(0)] },
  { value: "30", label: "Last 30 days", range: () => [daysAgo(29), daysAgo(0)] },
  { value: "month", label: "This month", range: () => { const d = new Date(); return [ymd(new Date(d.getFullYear(), d.getMonth(), 1)), ymd(d)]; } },
  { value: "all", label: "All time", range: () => ["", ""] },
];
/** The preset matching a from/to pair, or "custom". */
const presetOf = (from, to) => DATE_PRESETS.find((p) => { const [f, t] = p.range(); return f === from && t === to; })?.value || "custom";
/** API params for a filters' date range. */
const rangeParams = ({ from, to }) => ({
  date_from: from || "", date_to: to || "", tz_offset_min: from || to ? new Date().getTimezoneOffset() : "",
});
/** "Dec 1, 2026 – Dec 7, 2026" / "All time" / "Since …" / "Until …". */
const fmtDay = (s) => new Date(`${s}T00:00:00`).toLocaleDateString(undefined, { dateStyle: "medium" });
const rangeLabel = ({ from, to }) => {
  if (!from && !to) return "All time";
  if (from && to) return from === to ? fmtDay(from) : `${fmtDay(from)} – ${fmtDay(to)}`;
  return from ? `Since ${fmtDay(from)}` : `Until ${fmtDay(to)}`;
};
/** File-name slug for a range: "2026-12-01_to_2026-12-07" / "all-time". */
const rangeSlug = ({ from, to }) => (!from && !to ? "all-time" : `${from || "start"}_to_${to || today()}`);

/** "Date range" filter field: a preset menu plus From / To day pickers. Typing a day
 * switches the menu to "Custom range"; a From after To pulls the other end along so the
 * range is never inverted. Spans two filter-bar columns. */
function DateRangeFilter({ from, to, onChange }) {
  const preset = presetOf(from, to);
  const max = daysAgo(0);
  const setFrom = (v) => onChange(v, to && v && v > to ? v : to);
  const setTo = (v) => onChange(from && v && v < from ? v : from, v);
  const input = { flex: "1 1 0", minWidth: 0, padding: "0 8px" };
  return (
    <div className="ha-filter-field" style={{ gridColumn: "span 2" }}>
      <span>Date range</span>
      <div style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 0 }}>
        <select className="ha-input ha-select" aria-label="Date range preset" value={preset} style={{ flex: "0 1 132px" }}
          onChange={(e) => { const p = DATE_PRESETS.find((x) => x.value === e.target.value); if (p) onChange(...p.range()); }}>
          {DATE_PRESETS.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
          {preset === "custom" && <option value="custom">Custom range</option>}
        </select>
        <input type="date" className="ha-input" aria-label="From date" value={from} max={to || max}
          onChange={(e) => setFrom(e.target.value)} style={input} />
        <span style={{ color: C.textSoft, fontSize: 12.5 }}>to</span>
        <input type="date" className="ha-input" aria-label="To date" value={to} min={from || undefined} max={max}
          onChange={(e) => setTo(e.target.value)} style={input} />
      </div>
    </div>
  );
}
const REMINDER_OPTIONS = [
  { value: "", label: "All reminders" },
  { value: "scheduled", label: "Scheduled" },
  { value: "delivered", label: "Delivered" },
  { value: "dismissed", label: "Dismissed" },
  { value: "called_again", label: "Called again" },
  { value: "cancelled", label: "Cancelled" },
  { value: "none", label: "No reminder" },
];
/* Reminder state -> chip. No message is sent: a reminder shows in the caller's bell once
 * due ("Delivered" = due, still open). The time under the chip is the due time while
 * open, the close time once closed (see list_logs in phone_verification_service). */
export const REMINDERS = {
  scheduled: { label: "Scheduled", tone: "info" },
  delivered: { label: "Delivered", tone: "warn" },
  dismissed: { label: "Dismissed", tone: "good" },
  called_again: { label: "Called again", tone: "good" },
  cancelled: { label: "Cancelled", tone: "muted" },
};
const TONES = {
  good: { color: "#047857", bg: "#ECFDF3" },
  info: { color: "#1D4ED8", bg: "#EFF6FF" },
  warn: { color: "#B45309", bg: "#FFFBEB" },
  bad: { color: "#DC2626", bg: "#FEF2F2" },
  muted: { color: "#64748B", bg: "#F1F5F9" },
};
export const PHONE_SOURCES = {
  job: { label: "Job poster", color: "#2563EB", bg: "#EFF6FF" },
  company: { label: "Company HR", color: "#B45309", bg: "#FFFBEB" },
  recruiter: { label: "Recruiter", color: "#7C3AED", bg: "#F5F3FF" },
};
// By-contact "Latest outcome" filter: every outcome, plus "revisit due" (latest call is
// not interested and its revisit window has passed).
const REVISIT_DUE = "__revisit_due";
const LATEST_OUTCOME_OPTIONS = [
  { value: "", label: "All outcomes" },
  { value: REVISIT_DUE, label: "Not interested — revisit due" },
  ...OUTCOME_OPTIONS.map((o) => ({ value: o.value, label: o.label })),
];
const VIEW_MODES = [{ value: "calls", label: "Calls" }, { value: "contacts", label: "By contact" }];
// The square icon buttons in a call row's first column (edit, open in a new tab).
const ROW_ICON_BTN = { width: 30, height: 30, padding: 0, display: "inline-flex", alignItems: "center", justifyContent: "center" };
const EMPTY_CELL = { textAlign: "center", padding: "48px 16px", color: "#94A3B8" };
const SUBLINE = { marginTop: 3, fontSize: 12, color: C.textSoft };
const statusLabel = (s) => PHONE_STATUSES[s]?.label || s || "";
const today = () => new Date().toISOString().slice(0, 10);

/** Locale date + time for an ISO timestamp; "—" when empty. */
export const fmtTime = (iso) => {
  if (!iso) return "—";
  try { return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }); } catch { return "—"; }
};

/** "Answered" / "Unanswered" pill in the PHONE_STATUSES colours; nothing for unknown statuses. */
export function StatusPill({ status }) {
  const st = PHONE_STATUSES[status];
  if (!st) return null;
  return (
    <span style={{
      display: "inline-flex", alignItems: "center", gap: 6, padding: "3px 10px", borderRadius: 999,
      fontSize: 12, fontWeight: 700, whiteSpace: "nowrap", color: st.color, background: st.bg, border: `1px solid ${st.border}`,
    }}>
      <span style={{ width: 7, height: 7, borderRadius: 999, background: "currentColor" }} />{st.label}
    </span>
  );
}

/** Small tinted label (TONES colours). */
export function Chip({ tone, children }) {
  const t = TONES[tone] || TONES.muted;
  return (
    <span style={{ display: "inline-block", padding: "2px 8px", borderRadius: 6, fontSize: 12.5, fontWeight: 600, color: t.color, background: t.bg }}>
      {children}
    </span>
  );
}

/** The call's outcome label with its details underneath; a dash for calls without one. */
export function OutcomeCell({ status, outcome, details }) {
  const info = outcomeInfo(status, outcome);
  if (!info) return <span style={{ color: "#94A3B8" }}>—</span>;
  const detail = outcomeDetailText(details);
  return (
    <>
      <Chip tone={info.tone}>{info.label}</Chip>
      {detail && <div style={SUBLINE}>{detail}</div>}
    </>
  );
}

/** "1st" / "2nd" / "3rd" / "11th"… */
const ordinal = (n) => {
  const sfx = ["th", "st", "nd", "rd"];
  const v = n % 100;
  return `${n}${sfx[(v - 20) % 10] || sfx[v] || "th"}`;
};

/** Repeat tag under a call's number: the same number had an earlier call on a different
 * job (server `repeat`). Coloured by that earlier call's outcome tone. */
export function RepeatTag({ repeat }) {
  if (!repeat) return null;
  const prev = callLabel(repeat.prev_status, repeat.prev_outcome);
  const title = `${ordinal(repeat.n)} call to this number · previous: ${[prev, repeat.prev_by, shortDate(repeat.prev_at)].filter(Boolean).join(" · ")}`;
  return (
    <div style={{ marginTop: 3 }} title={title}>
      <Chip tone={callTone(repeat.prev_status, repeat.prev_outcome)}>{ordinal(repeat.n)} call</Chip>
    </div>
  );
}

/** "Calls | By contact" segmented switch for the call log. */
function ViewToggle({ value, onChange }) {
  return (
    <div role="tablist" aria-label="Phone logs view" style={{ display: "inline-flex", border: `1px solid ${C.border}`, borderRadius: 9, overflow: "hidden", background: "#fff", alignSelf: "flex-start" }}>
      {VIEW_MODES.map((m) => (
        <button key={m.value} type="button" role="tab" aria-selected={value === m.value} onClick={() => onChange(m.value)}
          style={{
            border: 0, padding: "7px 14px", fontSize: 13, fontWeight: 600, cursor: "pointer", fontFamily: "inherit",
            background: value === m.value ? C.primary : "transparent", color: value === m.value ? "#fff" : C.textSoft,
          }}>
          {m.label}
        </button>
      ))}
    </div>
  );
}

/** "By contact" view: one row per number with its latest outcome, call / job counts and
 * last call; a row expands into the number's full timeline across jobs. Uses the call
 * log's filters (`params`) plus `latest` (an outcome or REVISIT_DUE). */
function ContactsPanel({ params, latest, reloadKey, exportRef, onLogged }) {
  const [page, setPage] = useState(1);
  const [open, setOpen] = useState(null); // expanded row key
  const query = {
    ...params,
    outcome: latest && latest !== REVISIT_DUE ? latest : "",
    revisit_due: latest === REVISIT_DUE ? "true" : "",
  };
  const paramsKey = JSON.stringify(query);
  useEffect(() => { setPage(1); setOpen(null); }, [paramsKey]);
  const { data, loading, error } = usePagedFetch(
    getPhoneLogContacts, { ...query, page, page_size: PAGE_SIZE }, reloadKey, "Could not load contacts.");
  const items = data?.items || [];
  exportRef.current = async () => {
    const all = await fetchAllPages(getPhoneLogContacts, query);
    return {
      name: `phone-contacts-history-${today()}`, sheet: "By contact",
      head: ["Contact", "Company", "Phone", "Latest outcome", "Reason", "Revisit", "Total calls", "Jobs", "Last call", "Last caller", "Last job"],
      rows: all.map((r) => [r.contact_name, r.company, r.phone, callLabel(r.latest?.status, r.latest?.outcome),
        r.latest?.reason || "", r.latest?.revisit || "", r.calls, r.jobs, fmtTime(r.latest?.called_at),
        r.latest?.called_by?.name || "", r.latest?.job_title || ""]),
    };
  };

  return (
    <>
      {error && <div className="ha-errbanner">{error}</div>}
      <div className="ha-card" style={{ overflow: "hidden" }}>
        <div className="ha-table-scroll">
          <table className="ha-table" style={{ minWidth: 1100 }}>
            <thead className="ha-thead">
              <tr>
                <PlainHeader label="" width={36} />
                <PlainHeader label="Contact / Company" width={240} />
                <PlainHeader label="Phone" width={150} />
                <PlainHeader label="Latest outcome" width={260} />
                <PlainHeader label="Calls" align="center" width={70} />
                <PlainHeader label="Jobs" align="center" width={70} />
                <PlainHeader label="Last call" />
              </tr>
            </thead>
            <tbody>
              {loading && !data && <tr><td className="ha-td" colSpan={7} style={EMPTY_CELL}>Loading contacts…</td></tr>}
              {!loading && items.length === 0 && <tr><td className="ha-td" colSpan={7} style={EMPTY_CELL}>No contacts match these filters.</td></tr>}
              {items.map((row) => {
                const l = row.latest || {};
                const expanded = open === row.key;
                const toggle = () => setOpen(expanded ? null : row.key);
                const sub = [l.reason, l.revisit && (l.revisit === "Never" ? "Do not revisit" : `Revisit: ${l.revisit}`)].filter(Boolean).join(" · ");
                return [
                  <tr key={row.key} className="ha-row" style={{ cursor: "pointer" }} onClick={toggle}>
                    <td className="ha-td" style={{ textAlign: "center" }}>
                      <button type="button" aria-expanded={expanded} aria-label={expanded ? "Hide call history" : "Show call history"}
                        onClick={(e) => { e.stopPropagation(); toggle(); }}
                        style={{ border: 0, background: "transparent", cursor: "pointer", color: C.textSoft, padding: 2, display: "inline-flex" }}>
                        {expanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                      </button>
                    </td>
                    <td className="ha-td"><JobCell title={row.contact_name || "—"} company={row.company} /></td>
                    <td className="ha-td" style={{ whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }}>
                      {row.phone}
                      <LogCallShield jobId={l.job_id} phone={row.phone} pocName={row.contact_name}
                        company={row.company} called onLogged={onLogged} />
                    </td>
                    <td className="ha-td">
                      <Chip tone={callTone(l.status, l.outcome)}>{callLabel(l.status, l.outcome)}</Chip>
                      {sub && <div style={SUBLINE}>{sub}</div>}
                    </td>
                    <td className="ha-td" style={{ textAlign: "center", fontWeight: 600, color: C.text }}>{row.calls}</td>
                    <td className="ha-td" style={{ textAlign: "center", fontWeight: 600, color: C.text }}>{row.jobs}</td>
                    <td className="ha-td" style={{ color: C.textSoft }}>
                      <div style={{ whiteSpace: "nowrap" }}>{fmtTime(l.called_at)}</div>
                      <div style={SUBLINE}>{[l.called_by?.name && `by ${l.called_by.name}`, l.job_title && `on ${l.job_title}`].filter(Boolean).join(" · ")}</div>
                    </td>
                  </tr>,
                  expanded && (
                    <tr key={`${row.key}-history`}>
                      <td className="ha-td" />
                      <td className="ha-td" colSpan={6} style={{ background: "#FAFBFD" }}>
                        <ContactTimeline phone={row.phone} lookupJobId={l.job_id} showRemarks />
                      </td>
                    </tr>
                  ),
                ];
              })}
            </tbody>
          </table>
        </div>
      </div>
      <Pager page={page} total={data?.total || 0} loading={loading} setPage={setPage} />
    </>
  );
}

/** The call's comments (remarks), cut to one line with an ellipsis; hovering shows the
 * full text. Display only: exports read row.remarks directly, untruncated. */
function CommentCell({ text }) {
  if (!text) return <span style={{ color: "#94A3B8" }}>—</span>;
  return (
    <div title={text} style={{ maxWidth: "100%", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", color: C.textSoft, cursor: "default" }}>
      {text}
    </div>
  );
}

/** The reminder's state chip with its one time underneath. */
export function ReminderCell({ reminder }) {
  const r = REMINDERS[reminder?.state];
  if (!r) return <span style={{ color: "#94A3B8", fontSize: 12.5 }}>No reminder</span>;
  return (
    <>
      <Chip tone={r.tone}>{r.label}</Chip>
      <div style={{ ...SUBLINE, whiteSpace: "nowrap" }}>{fmtTime(reminder.at)}</div>
    </>
  );
}

/** Grey lock pill with the assignee's name (email on hover). */
export function AssigneePill({ user }) {
  if (!user) return <span style={{ color: "#94A3B8", fontSize: 12.5 }}>Unassigned</span>;
  return (
    <span title={user.email} style={{
      display: "inline-flex", alignItems: "center", gap: 5, padding: "2px 9px", borderRadius: 6,
      background: "#F1F5F9", color: "#475569", fontSize: 12.5, fontWeight: 600, whiteSpace: "nowrap",
    }}>
      <Lock size={11} /> {user.name}
    </span>
  );
}

/** Job title over company, the table's two-line job cell (`after` sits beside the title). */
function JobCell({ title, company, after = null }) {
  return (
    <>
      <div style={{ fontWeight: 600, color: C.text }}>{title || "—"}{after}</div>
      <div style={{ fontSize: 12.5, color: C.textSoft }}>{company}</div>
    </>
  );
}

/** Company (bold, the thing people scan/search by) over the job title in normal weight
 * (`after` sits beside the job title). */
function CompanyJobCell({ company, title, after = null }) {
  return (
    <>
      <div style={{ fontWeight: 600, color: C.text }}>{company || "—"}</div>
      <div style={{ fontSize: 12.5, color: C.textSoft }}>{title || "—"}{after}</div>
    </>
  );
}

/** Search box for a filter bar. */
function SearchBox({ value, onChange, placeholder, label }) {
  return (
    <div className="ha-filter-search">
      <Search size={16} />
      <input className="ha-input" value={value} onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder} aria-label={label} />
    </div>
  );
}

/** "Showing a–b of n" + Prev/Next; renders nothing when everything fits on one page. */
function Pager({ page, total, loading, setPage }) {
  if (total <= PAGE_SIZE) return null;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  return (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 12, padding: "0 4px", fontSize: 13, color: C.textSoft }}>
      <span>Showing {(page - 1) * PAGE_SIZE + 1}–{Math.min(page * PAGE_SIZE, total)} of {total}</span>
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <button className="ha-btn ha-btn-secondary" disabled={page <= 1 || loading} onClick={() => setPage((p) => Math.max(1, p - 1))}>Prev</button>
        <span>Page {page} of {totalPages}</span>
        <button className="ha-btn ha-btn-secondary" disabled={page >= totalPages || loading} onClick={() => setPage((p) => Math.min(totalPages, p + 1))}>Next</button>
      </div>
    </div>
  );
}

/**
 * Admin-only "Assignee" filter: a typeable combobox whose options come from
 * GET /phone-verifications/assignees?q=… (server-side, debounced). Reuses the
 * SearchableSelect (.ha-combo) styling. `value` is the selected {id, name, email} or
 * null ("All assignees"); `onChange` gets the same.
 */
function AssigneeFilter({ value, onChange }) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [highlight, setHighlight] = useState(0);
  const rootRef = useRef(null);
  const inputRef = useRef(null);
  const listboxId = useId();

  // Fetch matching business leads while the panel is open (debounced on the typed text).
  useEffect(() => {
    if (!open) return undefined;
    let cancelled = false;
    setLoading(true);
    const t = setTimeout(() => {
      getPhoneLogAssignees(query.trim())
        .then((res) => { if (!cancelled) { setItems(res?.items || []); setError(""); } })
        .catch((err) => { if (!cancelled) { setItems([]); setError(err?.message || "Couldn't load assignees."); } })
        .finally(() => { if (!cancelled) setLoading(false); });
    }, 300);
    return () => { cancelled = true; clearTimeout(t); };
  }, [open, query]);

  useEffect(() => {
    if (!open) return undefined;
    /** Closes the panel on a mousedown outside the field. */
    function onDocMouseDown(e) {
      if (rootRef.current && !rootRef.current.contains(e.target)) { setOpen(false); setQuery(""); }
    }
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, [open]);

  // Option 0 is "All assignees" (null); the rest are the fetched business leads.
  const options = [null, ...items];
  /** Open the panel with an empty query. */
  const openPanel = () => { if (!open) { setOpen(true); setQuery(""); setHighlight(0); } };
  /** Pick an assignee (or null for all) and close. */
  const choose = (opt) => {
    onChange(opt);
    setOpen(false);
    setQuery("");
    if (inputRef.current) inputRef.current.blur();
  };
  /** Keyboard: ↓/Enter opens; when open ↑/↓ move, Enter selects, Escape closes. */
  const onKeyDown = (e) => {
    if (!open) {
      if (e.key === "ArrowDown" || e.key === "Enter") { e.preventDefault(); openPanel(); }
      return;
    }
    if (e.key === "ArrowDown") { e.preventDefault(); setHighlight((h) => Math.min(options.length - 1, h + 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); setHighlight((h) => Math.max(0, h - 1)); }
    else if (e.key === "Enter") { e.preventDefault(); if (highlight < options.length) choose(options[highlight]); }
    else if (e.key === "Escape") { e.preventDefault(); setOpen(false); setQuery(""); }
  };
  const selectedLabel = value ? value.name || value.email : "";

  return (
    <div className="ha-filter-field ha-combo" ref={rootRef}>
      <span>Assignee</span>
      <div className="ha-combo-control">
        <input
          ref={inputRef}
          className="ha-input ha-combo-input"
          type="text"
          role="combobox"
          aria-expanded={open}
          aria-controls={listboxId}
          aria-autocomplete="list"
          aria-label="Filter by assignee"
          autoComplete="off"
          placeholder={selectedLabel || "All assignees"}
          value={open ? query : selectedLabel}
          title={value?.email || undefined}
          onChange={(e) => { openPanel(); setQuery(e.target.value); setHighlight(0); }}
          onFocus={openPanel}
          onMouseDown={openPanel}
          onKeyDown={onKeyDown}
        />
        {value && !open && (
          <button type="button" className="ha-combo-clear" title="Clear" aria-label="Clear assignee"
            onMouseDown={(e) => { e.preventDefault(); onChange(null); }}>
            <X size={13} />
          </button>
        )}
        <ChevronDown size={14} className="ha-combo-caret" />
      </div>
      {open && (
        <div className="ha-combo-panel" id={listboxId} role="listbox">
          <div role="option" aria-selected={!value} data-idx={0}
            className={"ha-combo-opt" + (highlight === 0 ? " is-active" : "") + (!value ? " is-selected" : "")}
            onMouseEnter={() => setHighlight(0)}
            onMouseDown={(e) => { e.preventDefault(); choose(null); }}>
            All assignees
          </div>
          {loading ? (
            <div className="ha-combo-empty">Loading…</div>
          ) : error ? (
            <div className="ha-combo-empty" style={{ color: "#B91C1C" }}>{error}</div>
          ) : items.length === 0 ? (
            <div className="ha-combo-empty" style={{ whiteSpace: "normal" }}>
              {query.trim() ? "No business leads match." : "No business leads yet — assign the role on User roles."}
            </div>
          ) : (
            items.map((u, i) => (
              <div key={u.id} role="option" aria-selected={value?.id === u.id} data-idx={i + 1} title={u.email}
                className={"ha-combo-opt" + (highlight === i + 1 ? " is-active" : "") + (value?.id === u.id ? " is-selected" : "")}
                onMouseEnter={() => setHighlight(i + 1)}
                onMouseDown={(e) => { e.preventDefault(); choose(u); }}>
                {u.name || u.email}
                {u.name && u.email && <span style={{ marginLeft: 6, fontSize: 12, color: "#94A3B8", fontWeight: 400 }}>{u.email}</span>}
              </div>
            ))
          )}
        </div>
      )}
    </div>
  );
}

/** Debounced search text: returns [input value, setter, committed value]; `onCommit` runs
 * (e.g. reset to page 1) whenever the committed value changes. */
function useDebouncedSearch(onCommit, initial = "") {
  const [query, setQuery] = useState(initial);
  const [q, setQ] = useState(initial);
  useEffect(() => {
    // Nothing new to commit (first render, or typed back to the committed text):
    // don't fire onCommit, so a restored page number isn't reset to 1.
    if (query.trim() === q) return undefined;
    const t = setTimeout(() => { setQ(query.trim()); onCommit(); }, 350);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [query]);
  return [query, setQuery, q];
}

/** Fetch `fetcher(params)` whenever `params` (compared as JSON) or `reloadKey` change. */
function usePagedFetch(fetcher, params, reloadKey, errorText) {
  const { tenant } = useTenant();
  const key = JSON.stringify(params);
  // Cached per panel (errorText is unique to each) + tenant + params: shown at once
  // when returning to this view, then refreshed quietly.
  const cacheKey = `phoneLogs:${tenant?.id || ""}:${errorText}:${key}`;
  const [data, setData] = useState(() => getCached(cacheKey) ?? null);
  const [loading, setLoading] = useState(() => getCached(cacheKey) === undefined);
  const [error, setError] = useState("");
  useEffect(() => {
    let cancelled = false;
    const cached = getCached(cacheKey);
    if (cached !== undefined) setData(cached);
    setLoading(cached === undefined);
    fetcher(JSON.parse(key))
      .then((res) => { if (!cancelled) { setCached(cacheKey, res); setData(res); setError(""); } })
      .catch((err) => { if (!cancelled) setError(err?.message || errorText); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
    // cacheKey is derived from key + errorText (+ tenant).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fetcher, key, reloadKey, errorText]);
  return { data, loading, error };
}

/** "Total contacts" drill-down: one row per DISTINCT job poster / company HR / recruiter
 *  number held (its newest job entry shown); `occurrences` = how many places hold it.
 *  `range` (the page's date range) keeps numbers added within it, like the tile.
 *  `scope` = the page's other filters ({ assignee, job_source, status, reminder }) and
 *  `initialQuery` its search, so the rows match the tile; `scopeText` describes them. */
function PhonesPanel({ range, scope, scopeText, initialQuery = "", reloadKey, exportRef, onLogged }) {
  const [source, setSource] = useState("");
  const [page, setPage] = useState(1);
  const [query, setQuery, q] = useDebouncedSearch(() => setPage(1), initialQuery);
  const scopeKey = `${range.from}|${range.to}|${JSON.stringify(scope)}`;
  useEffect(() => { setPage(1); }, [scopeKey]);
  const dates = rangeParams(range);
  const { data, loading, error } = usePagedFetch(
    getPhoneInventory, { source, q, ...dates, ...scope, page, page_size: PAGE_SIZE }, reloadKey, "Couldn't load phone numbers.");
  const items = data?.items || [];
  const by = data?.by_source || {};
  const sourceOptions = [
    { value: "", label: "All sources" },
    ...Object.entries(PHONE_SOURCES).map(([value, s]) => ({ value, label: `${s.label} (${by[value] ?? 0})` })),
  ];
  exportRef.current = async () => {
    const all = await fetchAllPages(getPhoneInventory, { source, q, ...dates, ...scope });
    return {
      name: `phone-contacts${source ? `-${source}` : ""}-${rangeSlug(range)}`, sheet: "Contacts",
      head: ["Phone", "Source", "Name", "Job title", "Company", "Added", "Appears in"],
      rows: all.map((r) => [r.phone, PHONE_SOURCES[r.source]?.label || r.source, r.name, r.job_title, r.company, fmtTime(r.added_at), r.occurrences || 1]),
    };
  };

  return (
    <>
      {error && <div className="ha-errbanner">{error}</div>}
      <div className="ha-card ha-filterbar" style={{ padding: "11px 14px", gridTemplateColumns: "repeat(2, minmax(0, 1fr))" }}>
        <Select label="Source" value={source} onChange={(v) => { setSource(v); setPage(1); }} options={sourceOptions} />
        <SearchBox value={query} onChange={setQuery} placeholder="Search number, name, company, job…" label="Search phone numbers" />
        <div style={{ ...SUBLINE, gridColumn: "1 / -1" }}>Numbers added: {rangeLabel(range)}.{scopeText ? ` Filters: ${scopeText}.` : ""}</div>
      </div>
      <div className="ha-card" style={{ overflow: "hidden" }}>
        <div className="ha-table-scroll">
          <table className="ha-table" style={{ minWidth: 860 }}>
            <thead className="ha-thead">
              <tr>
                <PlainHeader label="Phone" width={170} />
                <PlainHeader label="Source" width={130} />
                <PlainHeader label="Name" width={180} />
                <PlainHeader label="Company / Job" />
                <PlainHeader label="Added" width={160} />
              </tr>
            </thead>
            <tbody>
              {loading && !data && <tr><td className="ha-td" colSpan={5} style={EMPTY_CELL}>Loading phone numbers…</td></tr>}
              {!loading && items.length === 0 && <tr><td className="ha-td" colSpan={5} style={EMPTY_CELL}>No phone numbers match these filters.</td></tr>}
              {items.map((row, i) => {
                const src = PHONE_SOURCES[row.source] || {};
                return (
                  <tr key={`${row.source}-${row.job_id || row.recruiter_id}-${i}`} className="ha-row">
                    <td className="ha-td" style={{ whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums", color: C.text }}>
                      {row.phone}
                      {row.occurrences > 1 && (
                        <span title={`This number appears in ${row.occurrences} places (jobs / company HR / recruiter) — counted once`}
                          style={{ marginLeft: 6, fontSize: 11, fontWeight: 600, color: C.textSoft }}>×{row.occurrences}</span>
                      )}
                      <LogCallShield jobId={row.job_id} phone={row.phone} phoneSource={row.source}
                        pocName={row.name} company={row.company} onLogged={onLogged} />
                    </td>
                    <td className="ha-td">
                      <span style={{ padding: "2px 9px", borderRadius: 6, fontSize: 12, fontWeight: 600, color: src.color, background: src.bg, whiteSpace: "nowrap" }}>
                        {src.label || row.source}
                      </span>
                    </td>
                    <td className="ha-td" style={{ color: C.text }}>{row.name || "—"}</td>
                    <td className="ha-td"><CompanyJobCell company={row.company} title={row.job_title || (row.source === "recruiter" ? "" : "—")} /></td>
                    <td className="ha-td" style={{ whiteSpace: "nowrap", color: C.textSoft }}>{fmtTime(row.added_at)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
      <Pager page={page} total={data?.total || 0} loading={loading} setPage={setPage} />
    </>
  );
}

/** "Self-assigned jobs" drill-down: every currently assigned job, called or not —
 *  within the page's date range (`range`) and Assignee filter, the same scope as the tile. */
function AssignedJobsPanel({ range, assignee, reloadKey, exportRef, onLogged }) {
  const navigate = useNavigate();
  // Admin-only panel: admins may open any self-assigned job (the lock exempts them),
  // so a row click opens the job here, Ctrl/Cmd/middle-click in a new tab.
  const jobHref = (row) => `/jobs/${encodeURIComponent(row.job_id)}`;
  const [page, setPage] = useState(1);
  const [query, setQuery, q] = useDebouncedSearch(() => setPage(1));
  const rangeKey = `${range.from}|${range.to}`;
  useEffect(() => { setPage(1); }, [rangeKey, assignee]);
  const dates = rangeParams(range);
  const { data, loading, error } = usePagedFetch(
    getAssignedJobs, { q, ...dates, assignee, page, page_size: PAGE_SIZE }, reloadKey, "Couldn't load self-assigned jobs.");
  const items = data?.items || [];
  exportRef.current = async () => {
    const all = await fetchAllPages(getAssignedJobs, { q, ...dates, assignee });
    return {
      name: `self-assigned-jobs-${rangeSlug(range)}`, sheet: "Self-assigned jobs",
      head: ["Job title", "Company", "Assigned to", "Assigned on", "Phone", "Calls", "Last call status", "Last call outcome", "Last call at"],
      rows: all.map((r) => [r.job_title, r.company, r.assigned_to?.name, fmtTime(r.assigned_at), r.phone, r.calls,
        r.last_call ? statusLabel(r.last_call.status) : "Not called yet",
        r.last_call ? outcomeInfo(r.last_call.status, r.last_call.outcome)?.label || "" : "",
        r.last_call ? fmtTime(r.last_call.called_at) : ""]),
    };
  };

  return (
    <>
      {error && <div className="ha-errbanner">{error}</div>}
      <div className="ha-card ha-filterbar" style={{ padding: "11px 14px", gridTemplateColumns: "minmax(0, 1fr)" }}>
        <SearchBox value={query} onChange={setQuery} placeholder="Search job, company, assignee…" label="Search self-assigned jobs" />
        <div style={SUBLINE}>
          Assigned: {rangeLabel(range)}
          {assignee ? ", to the picked assignee (the Assignee filter on the Calls view)" : ""}.
        </div>
      </div>
      <div className="ha-card" style={{ overflow: "hidden" }}>
        <div className="ha-table-scroll">
          <table className="ha-table" style={{ minWidth: 980 }}>
            <thead className="ha-thead">
              <tr>
                <PlainHeader label="Company / Job" width={260} />
                <PlainHeader label="Assigned to" width={160} />
                <PlainHeader label="Assigned on" width={160} />
                <PlainHeader label="Phone" width={150} />
                <PlainHeader label="Calls" align="center" width={70} />
                <PlainHeader label="Last call" />
              </tr>
            </thead>
            <tbody>
              {loading && !data && <tr><td className="ha-td" colSpan={6} style={EMPTY_CELL}>Loading self-assigned jobs…</td></tr>}
              {!loading && items.length === 0 && <tr><td className="ha-td" colSpan={6} style={EMPTY_CELL}>No self-assigned jobs match.</td></tr>}
              {items.map((row) => (
                <tr key={row.job_id} className="ha-row ha-row-link"
                  title="Open this job (Ctrl/middle-click for a new tab)"
                  {...rowNav(jobHref(row), navigate, () => navigate(jobHref(row), { state: { from: "/phone-logs" } }))}>
                  <td className="ha-td"><CompanyJobCell company={row.company} title={row.job_title}
                    after={<OpenInNewTab href={jobHref(row)} label="Open this job in a new tab" style={{ color: C.textSoft, marginLeft: 4 }} />} /></td>
                  <td className="ha-td"><AssigneePill user={row.assigned_to} /></td>
                  <td className="ha-td" style={{ whiteSpace: "nowrap", color: C.textSoft }}>{fmtTime(row.assigned_at)}</td>
                  <td className="ha-td" style={{ whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }}>
                    {row.phone || "—"}
                    <LogCallShield jobId={row.job_id} phone={row.phone} company={row.company}
                      called={!!row.calls} onLogged={onLogged} />
                  </td>
                  <td className="ha-td" style={{ textAlign: "center", fontWeight: 600, color: row.calls ? C.text : "#94A3B8" }}>{row.calls}</td>
                  <td className="ha-td">
                    {row.last_call ? (
                      <>
                        <StatusPill status={row.last_call.status} />
                        <div style={SUBLINE}>
                          {[outcomeInfo(row.last_call.status, row.last_call.outcome)?.label, fmtTime(row.last_call.called_at),
                            row.last_call.called_by?.name].filter(Boolean).join(" · ")}
                        </div>
                      </>
                    ) : <span style={{ color: "#94A3B8", fontSize: 12.5 }}>Not called yet</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
      <Pager page={page} total={data?.total || 0} loading={loading} setPage={setPage} />
    </>
  );
}

const DEFAULT_FILTERS = { status: "", source: "", reminder: "", from: "", to: "", assignee: "" };
const SAVED_VIEW_KEY = "phoneLogs.savedView";
// The stat tiles and the list on screen re-fetch quietly this often while the tab is
// visible (and right away when it becomes visible again), so they stay current.
const AUTO_REFRESH_MS = 60_000;

/** Starting filters: the saved view's, else the defaults with the last 7 days. A view
 * saved before the date range existed (it had `days`) falls back to the last 7 days. */
function initialFilters(saved) {
  const { days, ...rest } = saved || {};
  const [from, to] = DATE_PRESETS.find((p) => p.value === "7").range();
  const hasRange = Object.prototype.hasOwnProperty.call(rest, "from");
  return { ...DEFAULT_FILTERS, from, to, ...rest, ...(hasRange ? {} : { from, to }) };
}

/** The Phone logs view saved earlier in this browser tab ({} when none / unreadable). */
function loadSavedView() {
  try {
    const v = JSON.parse(sessionStorage.getItem(SAVED_VIEW_KEY) || "{}");
    return v && typeof v === "object" ? v : {};
  } catch {
    return {};
  }
}

/**
 * Phone logs page: summary tiles, status / source / reminder / date (+ assignee, admins
 * only) filters, a debounced search box and a paged table of logged calls — every call in
 * the tenant for admins, only their own for a Business Lead. Clicking a tile switches
 * the table: call tiles → the call log at that status, "Total phones" → every number held,
 * "Self-assigned jobs" → every assigned job (both drill-downs admin only). The call log is fetched whenever filters,
 * search, page or Refresh change (it also feeds the tiles, so it loads in every view).
 */
export default function PhoneLogsPage() {
  const { isAdmin, tenant } = useTenant();
  const navigate = useNavigate();
  // What the user had picked last time in this tab (filters, search, page, view), so
  // coming Back from a job's page lands on the same list instead of the defaults.
  const [saved] = useState(loadSavedView);
  const [view, setView] = useState(saved.view || "calls");
  // `assignee` is a business lead's user id (admins only; "" = everyone).
  const [filters, setFilters] = useState(() => initialFilters(saved.filters));
  const [assignee, setAssignee] = useState(saved.assignee || null); // the picked {id, name, email}, for the picker label
  const [page, setPage] = useState(saved.page || 1);
  const [query, setQuery, q] = useDebouncedSearch(() => setPage(1), saved.query || "");
  // Never send `assignee` for a non-admin: the backend 403s a business lead passing one.
  // The date range goes out as date_from / date_to (+ tz offset), not as from / to.
  const range = { from: filters.from, to: filters.to };
  const logParams = {
    status: filters.status, source: filters.source || "", reminder: filters.reminder,
    assignee: isAdmin ? filters.assignee : "", ...rangeParams(range),
  };
  const requestParams = { ...logParams, q, page, page_size: PAGE_SIZE };
  // The call log for these exact params, cached: on Back the rows (and so the saved
  // scroll position) come back at once, then refresh quietly.
  const logsCacheKey = `phoneLogs:${tenant?.id || ""}:calls:${JSON.stringify(requestParams)}`;
  const [data, setData] = useState(() => getCached(logsCacheKey) ?? null);
  const [loading, setLoading] = useState(() => getCached(logsCacheKey) === undefined);
  const [error, setError] = useState("");
  const [reloadKey, setReloadKey] = useState(0);
  const [exporting, setExporting] = useState(false);
  const [exportFormat, setExportFormat] = useState("csv");
  const exportRef = useRef(null); // the on-screen list's CSV exporter (set by the active view)
  // The call-log row open in the "Edit call log" modal (null = closed).
  const [editing, setEditing] = useState(null);
  // Call log layout: "calls" (one row per call) or "contacts" (one row per number).
  const [mode, setMode] = useState(saved.mode || "calls");
  // By-contact "Latest outcome" filter: an outcome value, REVISIT_DUE or "" (all).
  const [latestOutcome, setLatestOutcome] = useState(saved.latestOutcome || "");

  // Remember the current view for this tab (see loadSavedView).
  useEffect(() => {
    try {
      sessionStorage.setItem(SAVED_VIEW_KEY, JSON.stringify(
        { view, filters, assignee, page, query: q, mode, latestOutcome }));
    } catch { /* storage unavailable: just don't remember */ }
  }, [view, filters, assignee, page, q, mode, latestOutcome]);

  /** Update one filter and jump back to page 1. */
  const setFilter = (key, value) => { setFilters((f) => ({ ...f, [key]: value })); setPage(1); };
  /** Set the date range (local "YYYY-MM-DD" days, "" = open) and jump back to page 1. */
  const setRange = (from, to) => { setFilters((f) => ({ ...f, from, to })); setPage(1); };

  // Keep the tiles and the list current: a quiet re-fetch every AUTO_REFRESH_MS while
  // the tab is visible, and at once when the user comes back to it. Cached views don't
  // flash a loading state (see usePagedFetch / the call-log effect below).
  useEffect(() => {
    const bump = () => { if (document.visibilityState === "visible") setReloadKey((k) => k + 1); };
    const t = setInterval(bump, AUTO_REFRESH_MS);
    document.addEventListener("visibilitychange", bump);
    return () => { clearInterval(t); document.removeEventListener("visibilitychange", bump); };
  }, []);
  /** Pick (or clear, with null) the Assignee filter. */
  const pickAssignee = (user) => { setAssignee(user); setFilter("assignee", user ? String(user.id) : ""); };
  /** Show the call log filtered to `status` ("" = all). */
  const showCalls = (status) => { setView("calls"); if (filters.status !== status) setFilter("status", status); };

  useEffect(() => {
    let cancelled = false;
    const cached = getCached(logsCacheKey);
    if (cached !== undefined) setData(cached);
    setLoading(cached === undefined);
    getPhoneLogs(requestParams)
      .then((res) => { if (!cancelled) { setCached(logsCacheKey, res); setData(res); setError(""); } })
      .catch((err) => { if (!cancelled) setError(err?.message || "Couldn't load phone logs."); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
    // logParams is derived from filters + isAdmin.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filters, isAdmin, q, page, reloadKey]);

  // The cache key of the params on screen now, so a quiet refresh that lands after the
  // filters / page changed doesn't overwrite the newer list.
  const currentLogsKey = useRef(logsCacheKey);
  currentLogsKey.current = logsCacheKey;
  /** Re-fetch the rows, total and tiles for the current filters together, without a
   * loading state (errors ignored — the next normal load surfaces them). Rows and tiles
   * must come from one response: an edited call can drop out of the Status / Reminder
   * filter, and a delete must refill the page, or the tiles stop matching the table. */
  const refreshQuietly = () => {
    const key = logsCacheKey;
    getPhoneLogs(requestParams)
      .then((res) => {
        setCached(key, res);
        if (res && currentLogsKey.current === key) setData(res);
      })
      .catch(() => {});
  };
  /** Admins: delete one call log, drop it from the current page, then refetch the page + tiles. */
  const deleteCall = async (row) => {
    if (!window.confirm("Delete this call log? It is removed from Phone logs and the job's history, and any flag it alone set on the number (invalid, do-not-call, warm) is lifted.")) return;
    try {
      await deletePhoneCallLog(row.id);
      setData((prev) => (prev ? {
        ...prev,
        items: (prev.items || []).filter((r) => String(r.id) !== String(row.id)),
        total: Math.max(0, (prev.total || 0) - 1),
      } : prev));
      refreshQuietly();
    } catch (err) {
      window.alert(err?.message || "Couldn't delete this call log.");
    }
  };
  /** After an edit: swap the updated call into the current page in place, then refetch
   *  the page + tiles (the call may no longer match the filters). */
  const onCallEdited = (updated) => {
    if (updated && updated.id != null) {
      setData((prev) => (prev ? {
        ...prev,
        items: (prev.items || []).map((r) => (String(r.id) === String(updated.id) ? { ...r, ...updated } : r)),
      } : prev));
    }
    refreshQuietly();
  };

  const items = data?.items || [];
  const total = data?.total || 0;
  const summary = data?.summary || {
    total: 0, answered: 0, unanswered: 0, assigned_jobs: 0, called_assigned_jobs: 0, total_phones: 0,
  };
  const callsAt = (status) => view === "calls" && filters.status === status;
  // "own" = a business lead's own calls (no tenant-wide drill-downs). Until the first
  // response lands, fall back to the role.
  const ownScope = data?.scope ? data.scope === "own" : !isAdmin;
  // Before the first response every tile shows "—", and the admin-only tiles (Total
  // contacts, Repeat calls) already hold their slot, so nothing pops in and reflows.
  const pending = !data;
  const tileValue = (v) => (pending ? "—" : v ?? 0);
  /** The call's job details page; a plain row click opens it here (Back returns
   *  here), Ctrl/Cmd/middle-click or the ↗ icon in a new tab. */
  const jobHref = (row) => `/jobs/${encodeURIComponent(row.job_id)}`;
  // The call's own page (/phone-logs/:id), opened in a new tab from the row's first column.
  const callHref = (row) => `/phone-logs/${encodeURIComponent(row.id)}`;
  const jobRowNav = (row) => (row.job_id
    ? rowNav(jobHref(row), navigate, () => navigate(jobHref(row), { state: { from: "/phone-logs" } }))
    : {});
  // Columns: the "Assigned to" column is admin-only (a business lead's list is already theirs).
  const callCols = ownScope ? 9 : 10;

  if ((view === "calls" || ownScope) && mode === "calls") {
    exportRef.current = async () => {
      const all = await fetchAllPages(getPhoneLogs, { ...logParams, q });
      const who = assignee && logParams.assignee ? `-${String(assignee.name || assignee.email || assignee.id).toLowerCase().replace(/[^a-z0-9]+/g, "-")}` : "";
      return {
        name: `phone-logs-${filters.status || "all"}${who}-${rangeSlug(range)}`, sheet: "Phone logs",
        head: ["Status", "Call outcome", "Outcome details", "Comments", "Job title", "Company", "Phone", "POC", "Called by",
          "Assigned to", "Called at", "Reminder", "Reminder time"],
        rows: all.map((r) => [statusLabel(r.status), outcomeInfo(r.status, r.outcome)?.label || "", outcomeDetailText(r.details),
          r.remarks || "", r.job_title, r.company, r.phone, r.contact_name, r.owner?.name || r.called_by?.name, r.assigned_to?.name || "",
          fmtTime(r.called_at), REMINDERS[r.reminder?.state]?.label || "No reminder",
          r.reminder?.at ? fmtTime(r.reminder.at) : ""]),
      };
    };
  }

  /** Save the list on screen (every page, current filters) in the selected format. */
  const doExport = async () => {
    if (!exportRef.current || exporting) return;
    setExporting(true);
    try {
      const { name, sheet, head, rows } = await exportRef.current();
      if (exportFormat === "json") downloadJson(`${name}.json`, head, rows);
      else if (exportFormat === "excel") saveBlob(`${name}.xlsx`, await exportPhoneLogsXlsx({ sheet, filename: `${name}.xlsx`, head, rows }));
      else downloadCsv(`${name}.csv`, head, rows);
    } catch (err) {
      setError(err?.message || "Couldn't build the export. Try again.");
    } finally {
      setExporting(false);
    }
  };

  return (
    <main className="ha-main">
      <div className="ha-pagehead">
        <div className="ha-pagehead-titles">
          <h1>Phone logs</h1>
          <p className="ha-sub">
            {ownScope
              ? "The calls you've logged, and the jobs you've self-assigned."
              : "Every logged call in this workspace, including jobs self-assigned by others. Visible to admins only."}
            {" "}<span style={{ fontWeight: 600 }}>Showing: {rangeLabel(range)}.</span>
          </p>
        </div>
        <div className="ha-pagehead-actions">
          <ExportButton format={exportFormat} onFormatChange={setExportFormat} onExport={doExport} exporting={exporting}
            title="Export the list below, with its filters" />
          <button className="ha-btn ha-btn-secondary" onClick={() => setReloadKey((k) => k + 1)} disabled={loading} title="Refresh">
            <RefreshCw size={16} className={loading ? "ha-spin" : ""} /> Refresh
          </button>
        </div>
      </div>

      <div className="ha-pagebody">
        {error && <div className="ha-errbanner">{error}</div>}

        {/* A grid, not a wrapping flex row: every tile gets an equal column and a narrow
            window wraps into even rows (never one stretched tile on a row of its own). */}
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 10 }}>
          {!ownScope && (pending || summary.total_phones != null) && (
            <StatCard value={tileValue(summary.total_phones)} label="Total contacts" color="#0891B2"
              onClick={() => setView("phones")} active={view === "phones"} />
          )}
          <StatCard value={tileValue(summary.total)} label="Total calls" color={C.primary}
            onClick={() => showCalls("")} active={callsAt("")} />
          <StatCard value={tileValue(summary.answered)} label="Answered" color="#047857"
            onClick={() => showCalls("answered")} active={callsAt("answered")} />
          <StatCard value={tileValue(summary.unanswered)} label="Unanswered" color="#DC2626"
            sub={pending ? "" : "contacts not yet reached"}
            onClick={() => showCalls("unanswered")} active={callsAt("unanswered")} />
          {ownScope ? (
            // A real link to My Workspace: a plain click opens it here on the
            // not-called bucket; Ctrl/middle-click / "Open in new tab" also work.
            <a {...linkProps("/library?bucket=notcalled", () => navigate("/library", { state: { bucket: "notcalled" } }))}
              title="Open My Workspace on the jobs you haven't called yet (Ctrl/middle-click for a new tab)"
              style={{ display: "flex", minWidth: 150, textDecoration: "none", color: "inherit" }}>
              <StatCard value={tileValue(summary.assigned_jobs)} label="My self-assigned jobs" color="#7C3AED"
                sub={pending ? "" : `${summary.called_assigned_jobs ?? 0} called`} />
            </a>
          ) : (
            <StatCard value={tileValue(summary.assigned_jobs)} label="Self-assigned jobs" color="#7C3AED"
              sub={pending ? "" : `${summary.called_assigned_jobs ?? 0} called`}
              onClick={() => setView("assigned")} active={view === "assigned"} />
          )}
          {!ownScope && (pending || summary.repeat_calls != null) && (
            <StatCard value={tileValue(summary.repeat_calls)} label="Repeat calls" color="#B45309"
              title="Calls placed to a number whose previous call was “Not interested”, inside its revisit window" />
          )}
        </div>

        {/* The drill-downs follow the same date range; let it be changed from there too. */}
        {!ownScope && (view === "phones" || view === "assigned") && (
          <div className="ha-card ha-filterbar" style={{ padding: "11px 14px", gridTemplateColumns: "repeat(4, minmax(0, 1fr))" }}>
            <DateRangeFilter from={filters.from} to={filters.to} onChange={setRange} />
          </div>
        )}
        {!ownScope && view === "phones" && <PhonesPanel range={range} reloadKey={reloadKey} exportRef={exportRef} onLogged={() => setReloadKey((k) => k + 1)}
          scope={{ assignee: logParams.assignee || "", job_source: logParams.source || "", status: logParams.status || "", reminder: logParams.reminder || "" }}
          scopeText={[
            assignee && logParams.assignee && `assigned to ${assignee.name || assignee.email}`,
            logParams.source && `source ${logParams.source}`,
            logParams.status && STATUS_OPTIONS.find((o) => o.value === logParams.status)?.label.toLowerCase(),
            logParams.reminder && `reminder ${REMINDER_OPTIONS.find((o) => o.value === logParams.reminder)?.label.toLowerCase()}`,
          ].filter(Boolean).join(", ")}
          initialQuery={q} />}
        {!ownScope && view === "assigned" && <AssignedJobsPanel range={range} assignee={filters.assignee} reloadKey={reloadKey} exportRef={exportRef} onLogged={() => setReloadKey((k) => k + 1)} />}

        {(view === "calls" || ownScope) && (
          <>
            <ViewToggle value={mode} onChange={setMode} />
            {/* The date range field spans two columns (preset + From / To). */}
            <div className="ha-card ha-filterbar" style={{ padding: "11px 14px", gridTemplateColumns: `repeat(${(isAdmin ? 6 : 5) + (mode === "contacts" ? 1 : 0)}, minmax(0, 1fr))` }}>
              <Select label="Status" value={filters.status} onChange={(v) => setFilter("status", v)} options={STATUS_OPTIONS} />
              <Select label="Source" value={filters.source || ""} onChange={(v) => setFilter("source", v)} options={SOURCE_OPTIONS} />
              <Select label="Reminder" value={filters.reminder} onChange={(v) => setFilter("reminder", v)} options={REMINDER_OPTIONS} />
              <DateRangeFilter from={filters.from} to={filters.to} onChange={setRange} />
              {isAdmin && <AssigneeFilter value={assignee} onChange={pickAssignee} />}
              {mode === "contacts" && (
                <Select label="Latest outcome" value={latestOutcome} onChange={setLatestOutcome} options={LATEST_OUTCOME_OPTIONS} />
              )}
              <SearchBox value={query} onChange={setQuery} placeholder="Search job, company, phone, POC…" label="Search phone logs" />
            </div>

            {mode === "contacts" && (
              <ContactsPanel params={{ ...logParams, q }} latest={latestOutcome} reloadKey={reloadKey} exportRef={exportRef}
                onLogged={() => setReloadKey((k) => k + 1)} />
            )}
            {mode === "calls" && (<>
            <div className="ha-card" style={{ overflow: "hidden" }}>
              <div className="ha-table-scroll">
                <table className="ha-table ha-table-compact" style={{ minWidth: ownScope ? 1190 : 1310 }}>
                  <thead className="ha-thead">
                    <tr>
                      <PlainHeader label="" width={84} />
                      <PlainHeader label="Status" width={112} />
                      <PlainHeader label="Company / Job" width={200} />
                      <PlainHeader label="Phone" width={130} />
                      <PlainHeader label="POC" width={110} />
                      <PlainHeader label="Call outcome" width={190} />
                      <PlainHeader label="Comments" width={150} />
                      <PlainHeader label="Reminder" width={140} />
                      {!ownScope && <PlainHeader label="Assigned to" width={120} />}
                      <PlainHeader label="Date" width={140} />
                    </tr>
                  </thead>
                  <tbody>
                    {loading && !data && <tr><td className="ha-td" colSpan={callCols} style={EMPTY_CELL}>Loading phone logs…</td></tr>}
                    {!loading && items.length === 0 && <tr><td className="ha-td" colSpan={callCols} style={EMPTY_CELL}>No calls match these filters.</td></tr>}
                    {items.map((row) => (
                      <tr key={row.id} className={`ha-row${row.job_id ? " ha-row-link" : ""}`}
                        title={row.job_id ? "Open this job (Ctrl/middle-click for a new tab)" : undefined}
                        {...jobRowNav(row)}>
                        <td className="ha-td" style={{ whiteSpace: "nowrap" }}>
                          <div style={{ display: "inline-flex", gap: 6 }}>
                            {/* Shown unless the server says no; it still enforces (403). */}
                            {row.can_edit !== false && (
                              <button type="button" className="ha-btn ha-btn-secondary" title="Edit call log"
                                aria-label={`Edit call log for ${row.phone || "this call"}`}
                                style={ROW_ICON_BTN}
                                onClick={(e) => { e.stopPropagation(); setEditing(row); }}>
                                <Pencil size={14} />
                              </button>
                            )}
                            {/* A real link, so right-click → "Open link in new tab" works too. */}
                            <a href={callHref(row)} target="_blank" rel="noopener" className="ha-btn ha-btn-secondary"
                              title="Open this call log in a new tab"
                              aria-label={`Open call log for ${row.phone || "this call"} in a new tab`}
                              style={{ ...ROW_ICON_BTN, textDecoration: "none" }}
                              onClick={(e) => e.stopPropagation()}
                              onAuxClick={(e) => e.stopPropagation()}
                              onKeyDown={(e) => e.stopPropagation()}>
                              <ExternalLink size={14} />
                            </a>
                            {isAdmin && (
                              <button type="button" className="ha-btn ha-btn-secondary" title="Delete call log (admins)"
                                aria-label={`Delete call log for ${row.phone || "this call"}`}
                                style={{ ...ROW_ICON_BTN, color: "#B91C1C" }}
                                onClick={(e) => { e.stopPropagation(); deleteCall(row); }}>
                                <Trash2 size={14} />
                              </button>
                            )}
                          </div>
                        </td>
                        <td className="ha-td"><StatusPill status={row.status} /></td>
                        <td className="ha-td"><CompanyJobCell company={row.company} title={row.job_title}
                          after={row.job_id && <OpenInNewTab href={jobHref(row)} label="Open this job in a new tab" style={{ color: C.textSoft, marginLeft: 4 }} />} /></td>
                        <td className="ha-td" style={{ whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }}>
                          {row.phone}
                          <RepeatTag repeat={row.repeat} />
                          <LogCallShield jobId={row.job_id} phone={row.phone} phoneSource={row.phone_source}
                            pocName={row.contact_name} company={row.company} called
                            onLogged={() => setReloadKey((k) => k + 1)} />
                        </td>
                        <td className="ha-td" style={{ color: C.text }}>{row.contact_name || "—"}</td>
                        <td className="ha-td"><OutcomeCell status={row.status} outcome={row.outcome} details={row.details} /></td>
                        <td className="ha-td"><CommentCell text={row.remarks} /></td>
                        <td className="ha-td"><ReminderCell reminder={row.reminder} /></td>
                        {!ownScope && <td className="ha-td"><AssigneePill user={row.assigned_to} /></td>}
                        <td className="ha-td" style={{ whiteSpace: "nowrap", color: C.textSoft }}>
                          {fmtTime(row.called_at)}
                          {!ownScope && (row.owner?.name || row.called_by?.name) && (
                            <div style={SUBLINE} title={row.owner?.email || row.called_by?.email}>by {row.owner?.name || row.called_by?.name}</div>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>

            <Pager page={page} total={total} loading={loading} setPage={setPage} />
            </>)}
          </>
        )}
      </div>
      {editing && createPortal(
        <PhoneVerifyModal
          key={editing.id}
          editCall={editing}
          jobId={editing.job_id}
          phone={editing.phone}
          pocName={editing.contact_name}
          company={editing.company}
          onSave={onCallEdited}
          onClose={() => setEditing(null)}
        />,
        document.body
      )}
    </main>
  );
}
