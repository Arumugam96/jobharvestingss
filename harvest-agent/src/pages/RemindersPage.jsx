import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  AlertTriangle, Calendar, CalendarClock, CalendarRange, Check, CheckCircle2, ChevronLeft, ChevronRight,
  Clock, ExternalLink, FileText, Handshake, Mail, Phone, PhoneCall, Plus, RefreshCw, Search, Undo2, Users,
  Video, X,
} from "lucide-react";
import { createReminder, getReminders, markFollowUpDone, updateReminder } from "../api";
import { callLabel } from "../components/ContactHistory";
import { C, GLASS_PANEL } from "../theme";
import { LinkedInIcon, WhatsAppIcon } from "../components/ui";
import { todayIso } from "../components/ConvertLeadModal";
import { useTenant } from "../TenantContext";

/* Reminders (/reminders): scheduled follow-ups, calls and submissions as a month
 * calendar or a paged agenda (GET /reminders/items). Users see the reminders they
 * created; admins see every reminder in the tenant ("Team"), can narrow to their own
 * ("Mine") or one owner, and get the owner's initials on each chip. Clicking
 * a day/reminder opens the day drawer (Mark done / Reopen / Snooze 1 day →
 * PATCH /reminders/items/{id}); "New reminder" opens the form (POST).
 *
 * Two sources share the calendar: stand-alone reminders (the form, `reminders`
 * table) and phone-log reminders (the reminder time set when logging a call, read
 * from the call log — `calls` in the same response). A phone-log reminder is a
 * "Call back" item: Mark done dismisses it through the existing follow-up endpoint
 * (only the caller may), "Open call log" goes to the call; it can't be reopened or
 * snoozed here — editing the call log changes its time. */

// Reminder kinds (backend: reminder_service.ReminderKind) → icon + "what is scheduled".
const CALL_TYPE = "Call back";
const TYPES = {
  "Follow-up": { icon: Mail, phrase: "Follow-up due" },
  Call: { icon: Phone, phrase: "Call scheduled" },
  "LinkedIn touch": { icon: LinkedInIcon, phrase: "LinkedIn message due" },
  "WhatsApp nudge": { icon: WhatsAppIcon, phrase: "WhatsApp nudge due" },
  Submission: { icon: FileText, phrase: "Submission due" },
  Interview: { icon: Video, phrase: "Interview scheduled" },
  "Rate confirmation": { icon: Handshake, phrase: "Rate confirmation due" },
  // Phone-log reminders only — not offered in the New reminder form.
  [CALL_TYPE]: { icon: PhoneCall, phrase: "Call back due", fromCall: true },
};
const STATUS_LABEL = { overdue: "Overdue", today: "Due today", upcoming: "Upcoming", done: "Completed" };
const DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const PAGE_SIZE = 10;
const NOTE_MAX = 500;

// ── Local-calendar date helpers (YYYY-MM-DD strings, never UTC) ──────────────
const pad = (n) => String(n).padStart(2, "0");
const iso = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const fromIso = (s) => { const [y, m, d] = s.split("-").map(Number); return new Date(y, m - 1, d); };
const addDays = (d, n) => new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);
const monthStart = (d) => new Date(d.getFullYear(), d.getMonth(), 1);
const fmt = (d, opts) => d.toLocaleDateString("en-GB", opts);
const longDate = (d) => fmt(d, { weekday: "long", day: "numeric", month: "short", year: "numeric" });
const shortDate = (d) => fmt(d, { day: "numeric", month: "short" });

const phraseOf = (r) => TYPES[r.type]?.phrase || r.type;
const join = (parts) => parts.filter((p) => p && String(p).trim()).join(" · ");

function statusOf(r, today) {
  if (r.status === "done") return "done";
  if (r.date < today) return "overdue";
  return r.date === today ? "today" : "upcoming";
}

function TypeIcon({ type, size }) {
  const Glyph = TYPES[type]?.icon || CalendarClock;
  return <Glyph size={size} />;
}

// Stat cards double as the status filter; "week" = upcoming within the next 7 days.
const STAT_CARDS = [
  { key: "overdue", label: "Overdue", Icon: AlertTriangle, color: "#DC2626", hint: "Past due and still open" },
  { key: "today", label: "Due today", Icon: Clock, color: "#B45309", hint: "Open reminders due today" },
  { key: "week", label: "Next 7 days", Icon: CalendarRange, color: C.primary, hint: "Upcoming within the next 7 days" },
  { key: "upcoming", label: "Upcoming", Icon: Calendar, color: C.text, hint: "Every open reminder after today" },
  { key: "done", label: "Completed", Icon: CheckCircle2, color: "#047857", hint: "Marked done" },
];
const NO_FILTERS = { status: "all", type: "all", owner: "all", q: "" };

/** Does reminder `r` (status `s`) fall under stat card `key`? */
function inStat(key, r, s, weekEnd) {
  return key === "week" ? s === "upcoming" && r.date <= weekEnd : s === key;
}

/** A phone-log reminder (a call view from GET /reminders/items `calls`) as a calendar item,
 * dated in the viewer's local time. */
function fromCall(c) {
  const due = new Date(c.follow_up_due_at);
  return {
    id: `call-${c.id}`, source: "call", logId: c.id, jobId: c.job_id,
    type: CALL_TYPE, company: c.company || c.contact_name || c.phone,
    title: join([callLabel(c.status, c.outcome), c.phone]),
    date: iso(due), time: `${pad(due.getHours())}:${pad(due.getMinutes())}`,
    poc: c.contact_name, role: c.job_title, note: c.remarks,
    status: c.follow_up_done_at ? "done" : "pending",
    owner: c.called_by?.name || "", mine: !!c.mine,
  };
}

const initials = (name) => (name || "?").split(/\s+/).map((w) => w[0]).slice(0, 2).join("").toUpperCase();

const sortByWhen = (a, b) => (a.date === b.date ? a.time.localeCompare(b.time) : a.date.localeCompare(b.date));

export default function RemindersPage() {
  const { isAdmin, canViewPhoneLogs } = useTenant();
  const navigate = useNavigate();
  const today = todayIso();
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [creating, setCreating] = useState(null); // null = calendar, else the form's initial date
  const [view, setView] = useState("month");
  const [cursor, setCursor] = useState(() => monthStart(new Date()));
  const [filters, setFilters] = useState(NO_FILTERS);
  const [scope, setScope] = useState("team"); // admins only: "team" (everyone) | "mine"
  const [page, setPage] = useState(1);
  const [drawer, setDrawer] = useState(null); // { date, focusId }
  const [busyId, setBusyId] = useState(null);
  const [toast, setToast] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const res = await getReminders();
      setItems([...(res?.items || []), ...(res?.calls || []).map(fromCall)]);
    } catch (err) {
      setError(err?.message || "Couldn't load reminders.");
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    if (!toast) return undefined;
    const t = setTimeout(() => setToast(""), 2400);
    return () => clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    if (!drawer) return undefined;
    const onKey = (e) => { if (e.key === "Escape") setDrawer(null); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [drawer]);

  const owners = useMemo(() => [...new Set(items.map((r) => r.owner))].sort(), [items]);
  const clients = useMemo(() => [...new Set(items.map((r) => r.company))].sort(), [items]);

  const weekEnd = iso(addDays(fromIso(today), 7));
  const teamView = isAdmin && scope === "team";
  // Whose reminders (scope + owner): the stat cards count this set; the other filters narrow it.
  const base = useMemo(() => items.filter((r) => (isAdmin && scope === "mine" ? r.mine : true)
    && (filters.owner === "all" || r.owner === filters.owner)), [items, isAdmin, scope, filters.owner]);

  const visible = useMemo(() => {
    const q = filters.q.trim().toLowerCase();
    return base.filter((r) => {
      if (filters.status !== "all" && !inStat(filters.status, r, statusOf(r, today), weekEnd)) return false;
      if (filters.type !== "all" && r.type !== filters.type) return false;
      return !q || `${r.company} ${r.poc} ${r.title} ${r.role}`.toLowerCase().includes(q);
    }).sort(sortByWhen);
  }, [base, filters, today, weekEnd]);

  const byDate = useMemo(() => {
    const map = {};
    for (const r of visible) (map[r.date] = map[r.date] || []).push(r);
    return map;
  }, [visible]);

  const counts = useMemo(() => {
    const c = Object.fromEntries(STAT_CARDS.map(({ key }) => [key, 0]));
    for (const r of base) {
      const s = statusOf(r, today);
      for (const { key } of STAT_CARDS) if (inStat(key, r, s, weekEnd)) c[key] += 1;
    }
    return c;
  }, [base, today, weekEnd]);

  const setFilter = (key, value) => { setFilters((f) => ({ ...f, [key]: value })); setPage(1); };
  const filtered = Object.keys(NO_FILTERS).some((k) => filters[k] !== NO_FILTERS[k]);
  const pageOfToday = () => {
    const i = visible.findIndex((r) => r.date >= today);
    return Math.floor((i < 0 ? Math.max(visible.length - 1, 0) : i) / PAGE_SIZE) + 1;
  };

  const replace = (updated) => setItems((list) => list.map((r) => (r.id === updated.id ? updated : r)));
  const act = async (r, changes, message) => {
    setBusyId(r.id);
    try {
      replace(await updateReminder(r.id, changes));
      setToast(message);
    } catch (err) {
      setToast(err?.message || "Couldn't update the reminder.");
    } finally {
      setBusyId(null);
    }
  };

  // Phone-log reminder: dismiss via the existing follow-up endpoint (caller only).
  const callDone = async (r) => {
    setBusyId(r.id);
    try {
      await markFollowUpDone(r.logId);
      setItems((list) => list.map((x) => (x.id === r.id ? { ...x, status: "done" } : x)));
      setToast(`${r.company} — call back marked done`);
    } catch (err) {
      setToast(err?.message || "Couldn't update the reminder.");
    } finally {
      setBusyId(null);
    }
  };
  // The call in Phone logs (admins / business leads), else the job it was logged on.
  const openCall = (r) => navigate(canViewPhoneLogs ? `/phone-logs/${r.logId}` : `/jobs/${encodeURIComponent(r.jobId)}`);

  const onCreated = (rec) => {
    setItems((list) => [...list, rec]);
    setCreating(null);
    setCursor(monthStart(fromIso(rec.date)));
    setDrawer({ date: rec.date, focusId: rec.id });
    setToast(`${rec.company} — ${phraseOf(rec)} on ${shortDate(fromIso(rec.date))}`);
  };

  const openForm = (date) => { setDrawer(null); setCreating(date || today); window.scrollTo({ top: 0 }); };

  return (
    <main className="ha-main rc-page">
      <style>{styles}</style>
      <div className="ha-pagehead">
        <div className="ha-pagehead-titles">
          <h1>{creating ? "New reminder" : "Reminders"}</h1>
          <p className="ha-sub">
            {creating
              ? "Schedule a follow-up, call or submission against a client."
              : teamView
                ? `Team view — every reminder in the workspace · ${owners.length} owner${owners.length === 1 ? "" : "s"}`
                : "Your scheduled follow-ups, calls and submissions."}
          </p>
        </div>
        <div className="ha-pagehead-actions">
          {creating ? (
            <button className="ha-btn ha-btn-secondary rc-hbtn" onClick={() => setCreating(null)}>
              <ChevronLeft size={15} /> Back to calendar
            </button>
          ) : (
            <>
              <button className="ha-btn ha-btn-secondary rc-hbtn" onClick={load} disabled={loading}>
                <RefreshCw size={14} /> Refresh
              </button>
              <button className="ha-btn ha-btn-primary rc-hbtn" onClick={() => openForm(null)}>
                <Plus size={15} /> New reminder
              </button>
            </>
          )}
        </div>
      </div>

      <div className="ha-pagebody">
        {error && <div className="ha-errbanner">{error}</div>}

        {creating ? (
          <ReminderForm initialDate={creating} clients={clients} onCancel={() => setCreating(null)}
            onCreated={onCreated} onInvalid={() => setToast("Check the highlighted fields")} />
        ) : (
          <>
            <div className="ha-runstats">
              {STAT_CARDS.map(({ key, label, Icon, color, hint }) => (
                <button key={key} type="button" title={hint} aria-pressed={filters.status === key}
                  className={`ha-runstat ha-runstat-btn rc-metric${filters.status === key ? " ha-runstat-active" : ""}`}
                  onClick={() => setFilter("status", filters.status === key ? "all" : key)}>
                  <b style={{ color }}>{counts[key]}</b>
                  <span className="rc-slabel"><Icon size={12} style={{ color }} />{label}</span>
                </button>
              ))}
            </div>

            <div className="ha-card rc-toolbar">
              <div className="rc-nav">
                <button className="ha-btn ha-btn-secondary rc-ibtn" aria-label="Previous month"
                  onClick={() => { setCursor((c) => new Date(c.getFullYear(), c.getMonth() - 1, 1)); setPage(1); }}>
                  <ChevronLeft size={17} />
                </button>
                <span className="rc-period">{fmt(cursor, { month: "long", year: "numeric" })}</span>
                <button className="ha-btn ha-btn-secondary rc-ibtn" aria-label="Next month"
                  onClick={() => { setCursor((c) => new Date(c.getFullYear(), c.getMonth() + 1, 1)); setPage(1); }}>
                  <ChevronRight size={17} />
                </button>
                <button className="ha-btn ha-btn-secondary rc-hbtn"
                  onClick={() => { setCursor(monthStart(new Date())); setPage(pageOfToday()); }}>Today</button>
              </div>
              <div className="rc-seg" role="group" aria-label="View">
                <button aria-pressed={view === "month"} onClick={() => setView("month")}>Month</button>
                <button aria-pressed={view === "agenda"} onClick={() => { setView("agenda"); setPage(pageOfToday()); }}>Agenda</button>
              </div>
              <div style={{ flex: "1 1 auto" }} />
              <select className="ha-input rc-field" aria-label="Filter by type" value={filters.type}
                onChange={(e) => setFilter("type", e.target.value)}>
                <option value="all">All types</option>
                {Object.keys(TYPES).map((t) => <option key={t} value={t}>{t}</option>)}
              </select>
              {isAdmin && (
                <div className="rc-seg" role="group" aria-label="Whose reminders">
                  <button aria-pressed={scope === "team"} onClick={() => { setScope("team"); setPage(1); }}>Team</button>
                  <button aria-pressed={scope === "mine"} onClick={() => { setScope("mine"); setFilter("owner", "all"); }}>Mine</button>
                </div>
              )}
              {teamView && (
                <select className="ha-input rc-field" aria-label="Filter by owner" value={filters.owner}
                  onChange={(e) => setFilter("owner", e.target.value)}>
                  <option value="all">All owners</option>
                  {owners.map((o) => <option key={o} value={o}>{o}</option>)}
                </select>
              )}
              <label className="rc-search">
                <Search size={15} />
                <input className="ha-input" type="search" placeholder="Company or POC" aria-label="Search company or POC"
                  value={filters.q} onChange={(e) => setFilter("q", e.target.value)} />
              </label>
              {filtered && (
                <button className="rc-link" onClick={() => { setFilters(NO_FILTERS); setPage(1); }}>
                  Clear filters
                </button>
              )}
            </div>

            {view === "month" ? (
              <MonthGrid cursor={cursor} today={today} byDate={byDate} selected={drawer?.date} showOwner={teamView}
                onOpen={(date, focusId = null) => setDrawer({ date, focusId })} onAdd={openForm} />
            ) : (
              <Agenda items={visible} today={today} page={page} setPage={setPage} showOwner={teamView}
                loading={loading} onOpen={(r) => setDrawer({ date: r.date, focusId: r.id })} />
            )}
          </>
        )}
      </div>

      {drawer && !creating && (
        <DayDrawer date={drawer.date} focusId={drawer.focusId} items={byDate[drawer.date] || []} today={today}
          busyId={busyId} onClose={() => setDrawer(null)} onAdd={() => openForm(drawer.date)}
          onDone={(r) => (r.source === "call" ? callDone(r) : act(r, { status: "done" }, `${r.company} marked done`))}
          onOpenCall={openCall} openCallLabel={canViewPhoneLogs ? "Open call log" : "Open job"}
          onReopen={(r) => act(r, { status: "pending" }, `${r.company} reopened`)}
          onSnooze={(r) => {
            const next = iso(addDays(fromIso(r.date), 1));
            act(r, { date: next }, `Snoozed to ${shortDate(fromIso(next))}`);
          }} />
      )}
      {toast && <div role="status" className="rc-toast">{toast}</div>}
    </main>
  );
}

// Month grid sizing: the weeks share the viewport height left below the toolbar
// (so the whole month shows without scrolling), never shorter than MIN_ROW_H.
const MIN_ROW_H = 70; // one card per day on short laptop screens
const DAY_HEAD_H = 40; // day number row + gap + cell padding
const CHIP_H = 29;     // one reminder card incl. gap
const LEGEND_H = 52;   // legend strip + page bottom padding

/** Row height that fits `weeks` rows between the grid's top and the viewport bottom. */
function useFitRowHeight(ref, weeks) {
  const [rowH, setRowH] = useState(110);
  useLayoutEffect(() => {
    const fit = () => {
      if (!ref.current) return;
      const top = ref.current.getBoundingClientRect().top + window.scrollY;
      setRowH(Math.max(MIN_ROW_H, Math.floor((window.innerHeight - top - LEGEND_H) / weeks)));
    };
    fit();
    window.addEventListener("resize", fit);
    return () => window.removeEventListener("resize", fit);
  }, [ref, weeks]);
  return rowH;
}

function MonthGrid({ cursor, today, byDate, selected, showOwner, onOpen, onAdd }) {
  const lead = (cursor.getDay() + 6) % 7; // Monday-first
  const start = addDays(cursor, -lead);
  // Only the weeks this month spans (4–6), so short months get taller rows.
  const monthDays = new Date(cursor.getFullYear(), cursor.getMonth() + 1, 0).getDate();
  const weeks = Math.ceil((lead + monthDays) / 7);
  const days = Array.from({ length: weeks * 7 }, (_, i) => addDays(start, i));
  const weeksRef = useRef(null);
  const rowH = useFitRowHeight(weeksRef, weeks);
  const fits = Math.max(1, Math.floor((rowH - DAY_HEAD_H) / CHIP_H)); // cards that fit in a cell
  return (
    <div className="ha-card" style={{ overflow: "hidden" }}>
      <div className="rc-scroll">
        <div className="rc-grid">
          <div className="rc-dow">{DOW.map((d, i) => <div key={d} className={i > 4 ? "rc-wkend" : ""}>{d}</div>)}</div>
          <div className="rc-weeks" ref={weeksRef} style={{ gridAutoRows: `${rowH}px` }}>
            {days.map((d) => {
              const dIso = iso(d);
              const list = byDate[dIso] || [];
              const overdue = list.filter((r) => statusOf(r, today) === "overdue").length;
              const shown = Math.min(list.length, fits); // the rest show as "+N" in the day header
              const cls = ["rc-day", d.getMonth() !== cursor.getMonth() && "rc-out",
                (d.getDay() === 0 || d.getDay() === 6) && "rc-weekend", dIso < today && "rc-past",
                dIso === today && "rc-today", dIso === selected && "rc-sel"].filter(Boolean).join(" ");
              return (
                <div key={dIso} role="button" tabIndex={0} className={cls} onClick={() => onOpen(dIso)}
                  onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onOpen(dIso); } }}
                  aria-label={`${longDate(d)}, ${list.length} reminders`}>
                  <span className="rc-dhead">
                    <span className="rc-dnum">{d.getDate()}</span>
                    {dIso === today && <span className="rc-dtag">Today</span>}
                    <span style={{ flex: 1 }} />
                    {list.length > shown && (
                      <span className="rc-more" title={`${list.length - shown} more — click the day to see all`}>+{list.length - shown}</span>
                    )}
                    {overdue > 0 && <span className="rc-dflag" title={`${overdue} overdue`}><AlertTriangle size={11} />{overdue}</span>}
                    <button type="button" className="rc-dadd" aria-label={`Add reminder on ${longDate(d)}`}
                      title="Add reminder" onClick={(e) => { e.stopPropagation(); onAdd(dIso); }}>
                      <Plus size={13} />
                    </button>
                  </span>
                  {list.slice(0, shown).map((r) => (
                    <span key={r.id} role="button" tabIndex={-1}
                      className={`rc-chip rc-s-${statusOf(r, today)}${r.source === "call" ? " rc-src-call" : ""}`}
                      title={`${r.company} — ${phraseOf(r)} at ${r.time} · ${r.title}${showOwner ? ` · ${r.owner}` : ""}`}
                      onClick={(e) => { e.stopPropagation(); onOpen(dIso, r.id); }}>
                      <span className="rc-cico"><TypeIcon type={r.type} size={11} /></span>
                      <span className="rc-ctime">{r.time}</span>
                      <span className="rc-ctext">{r.company}</span>
                      {showOwner && <span className="rc-cav">{initials(r.owner)}</span>}
                    </span>
                  ))}
                </div>
              );
            })}
          </div>
        </div>
      </div>
      <div className="rc-legend">
        {["overdue", "today", "upcoming", "done"].map((s) => (
          <span key={s}><i className={`rc-dot rc-s-${s}`} />{STATUS_LABEL[s]}</span>
        ))}
        <span><i className="rc-dot rc-src-call" />Phone-log reminder</span>
        <span className="rc-legend-tip">Hover a day and press + to add a reminder</span>
      </div>
    </div>
  );
}

function Agenda({ items, today, page, setPage, showOwner, loading, onOpen }) {
  const pages = Math.max(1, Math.ceil(items.length / PAGE_SIZE));
  const current = Math.min(page, pages);
  const from = (current - 1) * PAGE_SIZE;
  const slice = items.slice(from, from + PAGE_SIZE);
  if (!slice.length) {
    return (
      <div className="ha-card rc-empty">
        <strong>{loading ? "Loading reminders…" : "No reminders match these filters"}</strong>
        {!loading && "Clear the filters or add a new reminder."}
      </div>
    );
  }
  let lastDate = null;
  return (
    <div className="ha-card" style={{ overflow: "hidden" }}>
      {slice.map((r) => {
        const s = statusOf(r, today);
        const head = r.date !== lastDate;
        lastDate = r.date;
        const d = fromIso(r.date);
        return (
          <div key={r.id}>
            {head && (
              <div className="rc-agroup">
                <span className="rc-adate">{fmt(d, { day: "numeric", month: "short", year: "numeric" })}</span>
                <span className="rc-adow">
                  {fmt(d, { weekday: "long" })}{r.date === today ? " · Today" : r.date < today ? " · Past" : ""}
                </span>
              </div>
            )}
            <button type="button" className={`rc-arow${s === "done" ? " rc-is-done" : ""}${showOwner ? "" : " rc-no-owner"}`}
              onClick={() => onOpen(r)}>
              <span className="rc-atime">{r.time}</span>
              <span className="rc-aicon"><TypeIcon type={r.type} size={17} /></span>
              <span className="rc-amain">
                <span className="rc-atitle">{r.company} — {phraseOf(r)}</span>
                <span className="rc-ameta">{join([r.title, r.poc, r.role])}</span>
              </span>
              <span className={`rc-pill rc-s-${s}`}>{STATUS_LABEL[s]}</span>
              {showOwner && <span className="rc-aowner">{r.owner}</span>}
            </button>
          </div>
        );
      })}
      <div className="rc-pager">
        <span>Showing {from + 1}–{from + slice.length} of {items.length}</span>
        <span className="rc-pgroup">
          <button className="ha-btn ha-btn-secondary rc-ibtn rc-sm" aria-label="Previous page"
            disabled={current === 1} onClick={() => setPage(current - 1)}><ChevronLeft size={15} /></button>
          <span>Page {current} of {pages}</span>
          <button className="ha-btn ha-btn-secondary rc-ibtn rc-sm" aria-label="Next page"
            disabled={current === pages} onClick={() => setPage(current + 1)}><ChevronRight size={15} /></button>
        </span>
      </div>
    </div>
  );
}

function DayDrawer({ date, focusId, items, today, busyId, onClose, onAdd, onDone, onReopen, onSnooze,
  onOpenCall, openCallLabel }) {
  const open = items.filter((r) => r.status !== "done").length;
  return (
    <>
      <div className="rc-scrim" onClick={onClose} />
      <aside className="rc-drawer" role="dialog" aria-modal="true" aria-labelledby="rc-dr-title">
        <div className="rc-dr-head">
          <div>
            <h2 id="rc-dr-title">{longDate(fromIso(date))}</h2>
            <p>{items.length ? `${items.length} reminder${items.length === 1 ? "" : "s"} · ${open} open` : "No reminders scheduled"}</p>
          </div>
          <button className="ha-btn ha-btn-secondary rc-ibtn" aria-label="Close" onClick={onClose}><X size={17} /></button>
        </div>
        <div className="rc-dr-body">
          {!items.length && <div className="rc-empty"><strong>Nothing scheduled</strong>Add a reminder or adjust the filters.</div>}
          {items.map((r) => {
            const s = statusOf(r, today);
            const done = s === "done";
            const busy = busyId === r.id;
            return (
              <article key={r.id} className={`rc-item${done ? " rc-is-done" : ""}${r.id === focusId ? " rc-focus" : ""}`}>
                <div className="rc-itop">
                  <span className="rc-itime"><Clock size={13} />{r.time}</span>
                  <span className={`rc-pill rc-s-${s}`}>{STATUS_LABEL[s]}</span>
                </div>
                <h3>{r.company}</h3>
                <div className="rc-isub"><TypeIcon type={r.type} size={14} />{phraseOf(r)}</div>
                <div className="rc-imeta">{join([r.title, r.role])}</div>
                <div className="rc-ipoc"><Users size={14} />{join([r.poc, `owner ${r.owner}`])}</div>
                {r.note && <p className="rc-inote">{r.note}</p>}
                {r.source === "call" ? (
                  <div className="rc-iacts">
                    {!done && r.mine && (
                      <button className="ha-btn ha-btn-secondary rc-sm" disabled={busy} onClick={() => onDone(r)}>
                        <Check size={14} />Mark done
                      </button>
                    )}
                    <button className="ha-btn ha-btn-secondary rc-sm" onClick={() => onOpenCall(r)}>
                      <ExternalLink size={14} />{openCallLabel}
                    </button>
                    <span className="rc-isrc"><PhoneCall size={12} />From phone log</span>
                  </div>
                ) : (
                <div className="rc-iacts">
                  <button className="ha-btn ha-btn-secondary rc-sm" disabled={busy}
                    onClick={() => (done ? onReopen(r) : onDone(r))}>
                    {done ? <Undo2 size={14} /> : <Check size={14} />}{done ? "Reopen" : "Mark done"}
                  </button>
                  {!done && (
                    <button className="ha-btn ha-btn-secondary rc-sm" disabled={busy} onClick={() => onSnooze(r)}>
                      <Clock size={14} />Snooze 1 day
                    </button>
                  )}
                </div>
                )}
              </article>
            );
          })}
        </div>
        <div className="rc-dr-foot">
          <button className="ha-btn ha-btn-primary" style={{ flex: 1, justifyContent: "center" }} onClick={onAdd}>
            <Plus size={15} /> Add reminder for this day
          </button>
        </div>
      </aside>
    </>
  );
}

const REQUIRED = {
  company: "Enter the client name",
  type: "Pick what is scheduled",
  title: "Give the reminder a title",
  date: "Pick a date",
  time: "Pick a time",
};

function ReminderForm({ initialDate, clients, onCancel, onCreated, onInvalid }) {
  const [form, setForm] = useState({
    company: "", type: "", title: "", date: initialDate, time: "09:30", poc: "", role: "", note: "",
  });
  const [errors, setErrors] = useState({});
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const firstRef = useRef(null);
  useEffect(() => { firstRef.current?.focus(); }, []);

  const set = (key) => (e) => {
    const value = e.target.value;
    setForm((f) => ({ ...f, [key]: value }));
    if (value.trim()) setErrors((er) => ({ ...er, [key]: "" }));
  };

  const submit = async (e) => {
    e.preventDefault();
    const bad = Object.fromEntries(Object.entries(REQUIRED).filter(([k]) => !form[k].trim()));
    setErrors(bad);
    const firstBad = Object.keys(bad)[0];
    if (firstBad) { document.getElementById(`rc-f-${firstBad}`)?.focus(); onInvalid(); return; }
    setSaving(true);
    setSaveError("");
    try {
      onCreated(await createReminder({ ...form, company: form.company.trim(), title: form.title.trim() }));
    } catch (err) {
      setSaveError(err?.message || "Couldn't save the reminder.");
      setSaving(false);
    }
  };

  const field = (key, label, input, span = 3) => (
    <div className={`rc-f${errors[key] ? " rc-invalid" : ""}`} style={{ gridColumn: `span ${span}` }}>
      <label htmlFor={`rc-f-${key}`}>{label}{REQUIRED[key] && <i> *</i>}</label>
      {input}
      {errors[key] && <span className="rc-err"><AlertTriangle size={13} />{errors[key]}</span>}
    </div>
  );
  const text = (key, placeholder, extra = {}) => (
    <input id={`rc-f-${key}`} className="ha-input" type="text" value={form[key]} onChange={set(key)}
      placeholder={placeholder} {...extra} />
  );
  const when = join([form.date ? longDate(fromIso(form.date)) : "No date set", form.time]);

  return (
    <form className="ha-card rc-form" onSubmit={submit} noValidate autoComplete="off">
      <div className={`rc-preview${form.company || form.type ? "" : " rc-empty-state"}`}>
        <span className="rc-pv-ico"><TypeIcon type={form.type} size={17} /></span>
        <span className="rc-pv-main">
          <span className="rc-pv-label">{form.company.trim() || "Client name"} — {form.type ? TYPES[form.type].phrase : "what is scheduled"}</span>
          <span className="rc-pv-when">{when}</span>
        </span>
        <span className="rc-pv-tag">Preview</span>
      </div>

      <section className="rc-fsec">
        <h2 className="rc-fsec-title">Reminder details</h2>
        <div className="rc-fgrid">
          {field("company", "Client", text("company", "e.g. Zentrix GCC", { list: "rc-clients", maxLength: 255, ref: firstRef }))}
          {field("type", "What is scheduled", (
            <select id="rc-f-type" className="ha-input" value={form.type} onChange={set("type")}>
              <option value="">Select…</option>
              {Object.entries(TYPES).filter(([, k]) => !k.fromCall).map(([t, { phrase }]) => <option key={t} value={t}>{phrase}</option>)}
            </select>
          ))}
          {field("title", "Title", text("title", "e.g. Share revised profiles after feedback", { maxLength: 120 }), 6)}
          {field("date", "Date", <input id="rc-f-date" className="ha-input" type="date" value={form.date} onChange={set("date")} />)}
          {field("time", "Time", <input id="rc-f-time" className="ha-input" type="time" value={form.time} onChange={set("time")} />)}
        </div>
        <datalist id="rc-clients">{clients.map((c) => <option key={c} value={c} />)}</datalist>
      </section>

      <section className="rc-fsec">
        <h2 className="rc-fsec-title">Context</h2>
        <p className="rc-fsec-sub">All optional — fill in what you have.</p>
        <div className="rc-fgrid">
          {field("poc", "Point of contact", text("poc", "e.g. Meera Nair", { maxLength: 255 }))}
          {field("role", "Requirement", text("role", "e.g. Senior Data Engineer (C2H)", { maxLength: 255 }))}
          {field("note", "Comments", (
            <>
              <textarea id="rc-f-note" className="ha-input rc-area" rows={4} maxLength={NOTE_MAX} value={form.note}
                onChange={set("note")} placeholder="Anything worth remembering before this reminder comes up." />
              <span className="rc-count">{form.note.length} / {NOTE_MAX}</span>
            </>
          ), 6)}
        </div>
      </section>

      <div className="rc-fbar">
        <span className="rc-fnote">{saveError ? <span style={{ color: "#DC2626" }}>{saveError}</span> : <>Fields marked <i>*</i> are required.</>}</span>
        <span className="rc-fbtns">
          <button className="ha-btn ha-btn-secondary" type="button" onClick={onCancel} disabled={saving}>Cancel</button>
          <button className="ha-btn ha-btn-primary" type="submit" disabled={saving}>
            <Check size={15} /> {saving ? "Saving…" : "Save reminder"}
          </button>
        </span>
      </div>
    </form>
  );
}

/* Page-only styles (rc- prefix). Chrome — page head, glass cards, buttons, inputs,
 * stat tiles — comes from ThemeStyles' ha- classes; these only add the calendar
 * grid, agenda, drawer and form layout. Status tones: overdue red, today amber,
 * upcoming primary blue, done slate. Content inside glass cards stays filter-free. */
const styles = `
  .rc-hbtn{height:34px;padding:0 14px;font-size:13.5px;}
  .rc-ibtn{width:34px;height:34px;padding:0;justify-content:center;}
  .rc-sm{height:30px;padding:0 10px;font-size:12.5px;gap:6px;}
  .rc-ibtn.rc-sm{width:30px;padding:0;}
  .rc-page .ha-btn:disabled{opacity:.45;cursor:default;}

  .rc-metric{align-items:flex-start;}
  .rc-metric .rc-slabel{display:inline-flex;align-items:center;gap:5px;}

  .rc-toolbar{display:flex;align-items:center;flex-wrap:wrap;gap:10px;padding:10px 12px;}
  .rc-nav{display:flex;align-items:center;gap:8px;}
  .rc-period{min-width:140px;text-align:center;font-size:14px;font-weight:700;color:${C.text};}
  .rc-seg{display:inline-flex;background:rgba(241,245,249,.8);border:1px solid ${C.border};border-radius:9px;padding:3px;gap:3px;}
  .rc-seg button{border:0;background:transparent;border-radius:6px;height:28px;padding:0 14px;font:inherit;font-size:12.5px;font-weight:500;color:${C.textSoft};cursor:pointer;}
  .rc-seg button[aria-pressed="true"]{background:#fff;color:${C.text};font-weight:600;box-shadow:0 1px 2px rgba(16,24,40,.08);}
  .rc-field{min-width:140px;cursor:pointer;}
  .rc-search{position:relative;display:flex;align-items:center;}
  .rc-search svg{position:absolute;left:11px;color:#94A3B8;pointer-events:none;}
  .rc-search input{width:206px;padding-left:33px;}
  .rc-link{background:none;border:0;padding:0 2px;color:${C.primary};font:inherit;font-size:12.5px;font-weight:500;cursor:pointer;}
  .rc-link:hover{text-decoration:underline;}

  .rc-scroll{overflow-x:auto;}
  .rc-grid{min-width:790px;}
  .rc-dow,.rc-weeks{display:grid;grid-template-columns:repeat(7,1fr);}
  .rc-dow{border-bottom:1px solid ${C.border};background:linear-gradient(180deg,rgba(239,246,255,.75),rgba(248,250,252,.4));}
  .rc-dow div{padding:9px 12px;font-size:12px;font-weight:700;color:${C.textSoft};letter-spacing:.1em;text-transform:uppercase;}
  .rc-dow div.rc-wkend{color:#A5B4C8;}
  .rc-weeks{gap:1px;background:#E8EDF5;}
  .rc-day{position:relative;min-width:0;overflow:hidden;padding:5px 8px 6px;display:flex;flex-direction:column;gap:4px;
    background:rgba(255,255,255,.92);cursor:pointer;transition:background .15s, box-shadow .15s;outline:none;}
  .rc-day:hover{background:#F7FAFF;}
  .rc-day:focus-visible{box-shadow:inset 0 0 0 2px rgba(37,99,235,.45);}
  .rc-day.rc-weekend{background:rgba(248,250,252,.95);}
  .rc-day.rc-past:not(.rc-today) .rc-dnum{color:#7C8BA1;}
  .rc-day.rc-out{background:repeating-linear-gradient(135deg,#F8FAFC 0 6px,#F2F5F9 6px 12px);}
  .rc-day.rc-out .rc-dnum{color:#B6C2D2;font-weight:500;}
  .rc-day.rc-out .rc-chip{opacity:.7;}
  .rc-day.rc-today{background:linear-gradient(180deg,rgba(219,234,254,.85),rgba(239,246,255,.55) 60%,rgba(255,255,255,.9));
    box-shadow:inset 0 3px 0 ${C.primary};}
  .rc-day.rc-sel{box-shadow:inset 0 0 0 2px ${C.primary};}
  .rc-day.rc-today.rc-sel{box-shadow:inset 0 3px 0 ${C.primary}, inset 0 0 0 2px ${C.primary};}
  .rc-dhead{display:flex;align-items:center;gap:6px;min-height:24px;flex:none;}
  .rc-dnum{font-size:14px;font-weight:700;color:${C.text};min-width:26px;height:26px;display:inline-flex;align-items:center;justify-content:center;border-radius:999px;font-variant-numeric:tabular-nums;}
  .rc-day.rc-today .rc-dnum{background:${C.primary};color:#fff;box-shadow:0 2px 6px rgba(37,99,235,.35);}
  .rc-dtag{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:${C.primary};}
  .rc-dflag{display:inline-flex;align-items:center;gap:3px;font-size:10.5px;font-weight:700;color:#DC2626;background:#FEF2F2;border:1px solid #FBD5D5;border-radius:999px;padding:0 6px 0 4px;height:18px;}
  .rc-dadd{width:22px;height:22px;border-radius:7px;border:1px solid #BFDBFE;background:#fff;color:${C.primary};display:inline-flex;align-items:center;justify-content:center;padding:0;cursor:pointer;opacity:0;transform:scale(.85);transition:opacity .15s, transform .15s, background .15s;}
  .rc-day:hover .rc-dadd,.rc-day:focus-within .rc-dadd{opacity:1;transform:none;}
  .rc-dadd:hover{background:${C.primary};color:#fff;border-color:${C.primary};}
  .rc-chip{flex:none;display:flex;align-items:center;gap:6px;min-width:0;border-radius:7px;padding:2px 6px 2px 3px;font-size:12.5px;line-height:1.4;
    background:#fff;border:1px solid #DBEAFE;color:${C.secondary};box-shadow:0 1px 2px rgba(15,23,42,.05);transition:transform .12s, box-shadow .12s;}
  .rc-chip:hover{transform:translateY(-1px);box-shadow:0 4px 10px -4px rgba(15,23,42,.18);}
  .rc-cico{width:19px;height:19px;flex:none;border-radius:5px;display:inline-flex;align-items:center;justify-content:center;background:${C.pale};color:${C.primary};}
  .rc-ctime{font-weight:600;flex:none;font-variant-numeric:tabular-nums;opacity:.85;}
  .rc-ctext{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:500;color:${C.text};}
  .rc-cav{flex:none;width:19px;height:19px;border-radius:999px;background:#E0E7FF;color:#3730A3;font-size:9px;font-weight:700;display:inline-flex;align-items:center;justify-content:center;letter-spacing:.02em;}
  .rc-chip.rc-s-overdue{border-color:#FBD5D5;color:#B91C1C;background:#FFF7F7;}
  .rc-chip.rc-s-overdue .rc-cico{background:#FEE2E2;color:#DC2626;}
  .rc-chip.rc-s-today{border-color:#FDE68A;color:#B45309;background:#FFFCF2;}
  .rc-chip.rc-s-today .rc-cico{background:#FEF3C7;color:#B45309;}
  .rc-chip.rc-s-done{border-color:${C.border};color:#94A3B8;background:#F8FAFC;box-shadow:none;}
  .rc-chip.rc-s-done .rc-cico{background:#EEF2F6;color:#94A3B8;}
  .rc-chip.rc-s-done .rc-ctext{text-decoration:line-through;color:#94A3B8;}
  .rc-more{flex:none;display:inline-flex;align-items:center;height:18px;padding:0 7px;border-radius:999px;font-size:11px;font-weight:700;color:${C.primary};background:${C.pale};border:1px solid #BFDBFE;}
  .rc-legend{display:flex;flex-wrap:wrap;align-items:center;gap:18px;padding:7px 16px;border-top:1px solid ${C.border};}
  .rc-legend span{display:inline-flex;align-items:center;gap:7px;font-size:12px;color:${C.textSoft};}
  .rc-legend .rc-legend-tip{margin-left:auto;color:#94A3B8;}
  .rc-dot{display:inline-block;width:8px;height:8px;border-radius:999px;background:${C.primary};}
  .rc-dot.rc-s-overdue{background:#DC2626;}
  .rc-dot.rc-s-today{background:${C.accent};}
  .rc-dot.rc-s-done{background:#CBD5E1;}
  /* Phone-log reminders: dashed outline on the card, a matching legend swatch. */
  .rc-chip.rc-src-call{border-style:dashed;}
  .rc-dot.rc-src-call{background:transparent;border:1.5px dashed ${C.primary};width:9px;height:9px;}

  .rc-agroup{display:flex;align-items:baseline;gap:10px;padding:9px 18px;background:rgba(248,250,252,.7);border-bottom:1px solid #EFF2F7;}
  .rc-adate{font-size:12.5px;font-weight:600;color:${C.text};}
  .rc-adow{font-size:11.5px;color:#94A3B8;}
  .rc-arow{display:grid;grid-template-columns:64px 26px minmax(0,1fr) 110px 130px;align-items:center;gap:14px;width:100%;padding:12px 18px;border:0;border-bottom:1px solid #EFF2F7;background:transparent;font:inherit;text-align:left;cursor:pointer;color:${C.text};}
  .rc-arow.rc-no-owner{grid-template-columns:64px 26px minmax(0,1fr) 110px;}
  .rc-arow:hover{background:rgba(239,246,255,.6);}
  .rc-atime{font-size:12.5px;font-weight:600;color:${C.textSoft};font-variant-numeric:tabular-nums;}
  .rc-aicon{color:#94A3B8;display:inline-flex;}
  .rc-amain{min-width:0;}
  .rc-atitle,.rc-ameta,.rc-aowner{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
  .rc-atitle{font-size:13.5px;font-weight:600;}
  .rc-ameta,.rc-aowner{font-size:12px;color:${C.textSoft};margin-top:2px;}
  .rc-arow.rc-is-done .rc-atitle{text-decoration:line-through;color:${C.textSoft};font-weight:500;}
  .rc-pill{display:inline-flex;align-items:center;justify-content:center;font-size:11px;font-weight:600;padding:3px 10px;border-radius:999px;white-space:nowrap;border:1px solid #BFDBFE;background:${C.pale};color:${C.secondary};}
  .rc-pill.rc-s-overdue{background:#FEF2F2;border-color:#FBD5D5;color:#B91C1C;}
  .rc-pill.rc-s-today{background:#FFFBEB;border-color:#FDE68A;color:#B45309;}
  .rc-pill.rc-s-done{background:#F1F5F9;border-color:${C.border};color:${C.textSoft};}
  .rc-pager{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 18px;font-size:12.5px;color:${C.textSoft};}
  .rc-pgroup{display:flex;align-items:center;gap:9px;}
  .rc-empty{padding:48px 16px;text-align:center;color:${C.textSoft};font-size:13px;}
  .rc-empty strong{display:block;color:${C.text};font-size:14px;margin-bottom:5px;}

  .rc-scrim{position:fixed;inset:0;background:rgba(15,23,42,.34);z-index:1000;}
  .rc-drawer{position:fixed;top:0;right:0;height:100%;width:min(440px,100%);z-index:1001;display:flex;flex-direction:column;${GLASS_PANEL}border-radius:0;box-shadow:-20px 0 48px rgba(15,23,42,.16);color:${C.text};}
  .rc-dr-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:18px 20px;border-bottom:1px solid ${C.border};}
  .rc-dr-head h2{margin:0;font-size:16px;font-weight:700;}
  .rc-dr-head p{margin:4px 0 0;font-size:12.5px;color:${C.textSoft};}
  .rc-dr-body{flex:1;overflow-y:auto;padding:16px 20px;display:flex;flex-direction:column;gap:12px;}
  .rc-dr-foot{padding:14px 20px;border-top:1px solid ${C.border};display:flex;}
  .rc-item{border:1px solid ${C.border};border-radius:10px;padding:14px 15px;background:#fff;}
  .rc-item.rc-focus{border-color:${C.primary};box-shadow:0 0 0 3px rgba(37,99,235,.12);}
  .rc-item.rc-is-done{background:#F8FAFC;}
  .rc-item h3{margin:0 0 4px;font-size:15px;font-weight:600;}
  .rc-item.rc-is-done h3{color:${C.textSoft};}
  .rc-itop{display:flex;align-items:center;justify-content:space-between;margin-bottom:9px;}
  .rc-itime{display:inline-flex;align-items:center;gap:5px;font-size:12.5px;font-weight:600;color:${C.textSoft};}
  .rc-isub,.rc-ipoc{display:flex;align-items:center;gap:7px;font-size:12.5px;}
  .rc-isub{font-weight:600;color:${C.secondary};margin-bottom:6px;}
  .rc-item.rc-is-done .rc-isub{color:${C.textSoft};text-decoration:line-through;}
  .rc-imeta,.rc-ipoc{color:${C.textSoft};font-size:12.5px;}
  .rc-ipoc{margin-top:7px;}
  .rc-inote{margin:11px 0 0;font-size:12.5px;color:${C.textSoft};line-height:1.55;background:#F8FAFC;border:1px solid #EFF2F7;border-radius:8px;padding:9px 11px;white-space:pre-wrap;}
  .rc-iacts{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:12px;}
  .rc-isrc{margin-left:auto;display:inline-flex;align-items:center;gap:5px;font-size:11.5px;font-weight:600;color:${C.textSoft};}

  .rc-form{max-width:940px;overflow:hidden;}
  .rc-preview{display:flex;align-items:center;gap:12px;padding:16px 24px;border-bottom:1px solid ${C.border};}
  .rc-pv-ico{width:34px;height:34px;flex:none;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;background:${C.pale};color:${C.primary};border:1px solid #BFDBFE;}
  .rc-pv-main{display:flex;flex-direction:column;gap:2px;min-width:0;}
  .rc-pv-label{font-size:14px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
  .rc-empty-state .rc-pv-label{color:#94A3B8;font-weight:500;}
  .rc-pv-when{font-size:12px;color:${C.textSoft};}
  .rc-pv-tag{margin-left:auto;font-size:10.5px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:#94A3B8;border:1px solid ${C.border};border-radius:999px;padding:3px 9px;}
  .rc-fsec{padding:20px 24px 22px;}
  .rc-fsec + .rc-fsec{border-top:1px solid ${C.border};}
  .rc-fsec-title{margin:0;font-size:11px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:${C.textSoft};}
  .rc-fsec-sub{margin:5px 0 0;font-size:12.5px;color:#94A3B8;}
  .rc-fgrid{display:grid;grid-template-columns:repeat(6,1fr);gap:16px 18px;margin-top:14px;}
  .rc-f{display:flex;flex-direction:column;gap:7px;min-width:0;}
  .rc-f label{font-size:12.5px;font-weight:600;color:${C.text};}
  .rc-f label i,.rc-fnote i{color:#DC2626;font-style:normal;}
  .rc-f .ha-input{width:100%;height:38px;}
  .rc-f .rc-area{height:auto;min-height:98px;padding:10px 12px;line-height:1.55;resize:vertical;font-family:inherit;}
  .rc-count{align-self:flex-end;font-size:11.5px;color:#94A3B8;}
  .rc-err{display:flex;align-items:center;gap:5px;font-size:12px;color:#DC2626;}
  .rc-invalid .ha-input{border-color:#DC2626;box-shadow:0 0 0 3px rgba(220,38,38,.09);}
  .rc-fbar{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;padding:14px 24px;border-top:1px solid ${C.border};}
  .rc-fnote{font-size:12px;color:#94A3B8;}
  .rc-fbtns{display:flex;gap:9px;}

  .rc-toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);z-index:1100;background:#0F2A4A;color:#fff;border-radius:10px;padding:12px 16px;font-size:13.5px;box-shadow:0 10px 30px rgba(15,23,42,.35);}

  @media (max-width:760px){
    .rc-fgrid{grid-template-columns:repeat(2,1fr);}
    .rc-f{grid-column:span 2 !important;}
    .rc-arow,.rc-arow.rc-no-owner{grid-template-columns:56px 22px minmax(0,1fr);row-gap:7px;}
    .rc-arow .rc-pill,.rc-arow .rc-aowner{grid-column:3;justify-self:start;}
    .rc-search input{width:100%;}
  }
`;
