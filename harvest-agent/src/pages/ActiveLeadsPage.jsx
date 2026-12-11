import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useNavigate } from "react-router-dom";
import { ArrowLeft, TrendingUp, RefreshCw, PauseCircle, PlayCircle, X, AlertCircle } from "lucide-react";
import { getActiveLeads, holdActiveLead, activateActiveLead } from "../api";
import { C } from "../theme";
import { SourceChip } from "../components/ui";
import { linkProps } from "../lib/openLink";
import { useTenant } from "../TenantContext";
import { todayIso } from "../components/ConvertLeadModal";

/* Active Leads (/active-leads): jobs converted from My Workspace with their demand
 * count and due date, soonest due first (GET /jobs/leads/active). Business leads
 * see the leads they converted; admins see every lead, with who converted it.
 * Each lead is Active or On hold. "Hold" (the converter or an admin) asks for a
 * mandatory comment; the comment shows on hover of the "!" next to the status.
 * "Make active" puts an on-hold lead back to Active and clears the comment. */

const DAY_MS = 86400000;
const TONES = {
  ok: { color: "#047857", bg: "#ECFDF3" },
  soon: { color: "#B45309", bg: "#FFFBEB" },
  late: { color: "#DC2626", bg: "#FEF2F2" },
};

/** Whole days from today to an ISO date (negative = past), both in local time. */
function daysUntil(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  const [ty, tm, td] = todayIso().split("-").map(Number);
  return Math.round((new Date(y, m - 1, d) - new Date(ty, tm - 1, td)) / DAY_MS);
}

function fmtDate(isoOrDate) {
  if (!isoOrDate) return "—";
  // A bare "YYYY-MM-DD" is a local calendar date (new Date() would read it as UTC).
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(isoOrDate);
  const d = m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : new Date(isoOrDate);
  return d.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric" });
}

function dueInfo(iso) {
  const days = daysUntil(iso);
  if (days < 0) return { tone: "late", text: `${fmtDate(iso)} · overdue` };
  if (days === 0) return { tone: "soon", text: `${fmtDate(iso)} · today` };
  if (days <= 7) return { tone: "soon", text: `${fmtDate(iso)} · ${days}d left` };
  return { tone: "ok", text: fmtDate(iso) };
}

const HOLD_COMMENT_MAX = 2000;
const STATUS_TONES = {
  active: { label: "Active", color: "#047857", bg: "#ECFDF3", border: "#A7F3D0" },
  hold: { label: "On hold", color: "#B45309", bg: "#FFFBEB", border: "#FDE68A" },
};

const TIP_W = 260;

/** Status badge; on hold it carries a "!" that shows the hold comment on hover/focus.
 * The tooltip is portalled to <body>: the glass cards' backdrop-filter would
 * otherwise become the containing block for position:fixed and offset it. */
function StatusCell({ lead }) {
  const [pos, setPos] = useState(null);
  const isHold = lead.status === "hold";
  const tone = STATUS_TONES[isHold ? "hold" : "active"];
  const meta = [lead.hold_by_name, lead.hold_at ? fmtDate(lead.hold_at) : ""].filter(Boolean).join(" · ");
  const show = (e) => {
    const r = e.currentTarget.getBoundingClientRect();
    const center = r.left + r.width / 2;
    const left = Math.max(8, Math.min(center - TIP_W / 2, window.innerWidth - TIP_W - 8));
    setPos({ left, top: r.bottom + 8, arrow: center - left });
  };
  const hide = () => setPos(null);
  return (
    <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
      <span style={{ display: "inline-flex", alignItems: "center", gap: 5, padding: "3px 10px", borderRadius: 999, fontSize: 12, fontWeight: 600, whiteSpace: "nowrap", color: tone.color, background: tone.bg, border: `1px solid ${tone.border}` }}>
        <span style={{ width: 6, height: 6, borderRadius: "50%", background: tone.color }} />
        {tone.label}
      </span>
      {isHold && lead.hold_comment && (
        <span tabIndex={0} role="button" aria-label="Show hold comment"
          onMouseEnter={show} onMouseLeave={hide} onFocus={show} onBlur={hide}
          style={{ display: "inline-flex", alignItems: "center", justifyContent: "center", width: 16, height: 16, borderRadius: "50%", border: "1.5px solid #D97706", color: "#D97706", fontSize: 10.5, fontWeight: 800, cursor: "pointer", lineHeight: 1, flex: "none" }}>
          !
        </span>
      )}
      {pos && createPortal(
        <div role="tooltip" style={{
          position: "fixed", left: pos.left, top: pos.top, zIndex: 1200, width: TIP_W, boxSizing: "border-box",
          background: "#fff", color: C.text, border: "1px solid #E2E8F0", borderRadius: 8, padding: "9px 12px",
          fontSize: 12.5, lineHeight: 1.45, boxShadow: "0 8px 24px rgba(15,23,42,.14)", pointerEvents: "none",
        }}>
          <span style={{ position: "absolute", top: -5, left: pos.arrow - 5, width: 10, height: 10, background: "#fff", borderLeft: "1px solid #E2E8F0", borderTop: "1px solid #E2E8F0", transform: "rotate(45deg)" }} />
          <div style={{ fontSize: 10.5, fontWeight: 700, letterSpacing: ".06em", textTransform: "uppercase", color: "#B45309", marginBottom: 3 }}>Hold reason</div>
          <div style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>{lead.hold_comment}</div>
          {meta && <div style={{ marginTop: 6, paddingTop: 6, borderTop: "1px solid #F1F5F9", fontSize: 11.5, color: C.textSoft }}>{meta}</div>}
        </div>,
        document.body,
      )}
    </span>
  );
}

/** "Put on hold" dialog: the comment (why) is mandatory. */
function HoldModal({ lead, busy, error, onSubmit, onClose }) {
  const [comment, setComment] = useState("");
  const [touched, setTouched] = useState(false);
  const ref = useRef(null);
  useEffect(() => { ref.current?.focus(); }, []);
  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape" && !busy) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onClose]);
  const ok = comment.trim().length > 0;
  const submit = (e) => {
    e.preventDefault();
    setTouched(true);
    if (!ok) { ref.current?.focus(); return; }
    onSubmit(comment.trim());
  };
  return (
    <div onMouseDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}
      style={{ position: "fixed", inset: 0, background: "rgba(15,23,42,.45)", display: "flex", alignItems: "center", justifyContent: "center", padding: 24, zIndex: 1000 }}>
      <form role="dialog" aria-modal="true" aria-labelledby="alp-hold-title" onSubmit={submit} noValidate
        style={{ width: "100%", maxWidth: 460, background: "#fff", borderRadius: 12, boxShadow: "0 20px 50px rgba(15,23,42,.3)", overflow: "hidden", color: C.text }}>
        <div style={{ display: "flex", alignItems: "flex-start", gap: 12, padding: "16px 20px", borderBottom: `1px solid ${C.border}` }}>
          <div id="alp-hold-title" style={{ fontSize: 15, fontWeight: 600, display: "inline-flex", alignItems: "center", gap: 8 }}>
            <PauseCircle size={16} color="#B45309" /> Put lead on hold
          </div>
          <button type="button" onClick={onClose} disabled={busy} aria-label="Close"
            style={{ marginLeft: "auto", border: "none", background: "transparent", color: C.textSoft, cursor: "pointer", lineHeight: 0, padding: 3 }}>
            <X size={18} />
          </button>
        </div>
        <div style={{ padding: "16px 20px", fontSize: 13.5, lineHeight: 1.5 }}>
          <div style={{ background: C.pale, border: "1px solid #BFDBFE", borderRadius: 8, padding: "10px 12px", marginBottom: 14 }}>
            <b style={{ display: "block" }}>{lead.job_title || "(job removed)"}</b>
            <span style={{ fontSize: 12.5, color: C.textSoft }}>{lead.company} · {lead.demand_count} position{lead.demand_count === 1 ? "" : "s"} · due {fmtDate(lead.due_date)}</span>
          </div>
          <label style={{ display: "flex", flexDirection: "column", gap: 5 }}>
            <span style={{ fontSize: 11, fontWeight: 600, textTransform: "uppercase", letterSpacing: "0.06em", color: "#94A3B8" }}>
              Comment<span style={{ color: "#DC2626" }}> *</span>
            </span>
            <textarea ref={ref} rows={4} maxLength={HOLD_COMMENT_MAX} value={comment} disabled={busy}
              onChange={(e) => setComment(e.target.value)}
              placeholder="Why is this lead on hold? e.g. client paused hiring until January"
              style={{
                width: "100%", boxSizing: "border-box", resize: "vertical", borderRadius: 8, padding: "9px 11px",
                fontSize: 13.5, fontFamily: "inherit", color: C.text, outline: "none",
                border: `1px solid ${touched && !ok ? "#DC2626" : "#CBD5E1"}`, background: touched && !ok ? "#FEF2F2" : "#fff",
              }} />
            {touched && !ok && <span style={{ fontSize: 12, color: "#DC2626" }}>A comment is required to put this lead on hold.</span>}
          </label>
          {error && (
            <div style={{ display: "flex", alignItems: "center", gap: 7, marginTop: 12, fontSize: 12.5, borderRadius: 8, padding: "8px 11px", background: "#FEF2F2", border: "1px solid #FCA5A5", color: "#B91C1C" }}>
              <AlertCircle size={14} /> {error}
            </div>
          )}
        </div>
        <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, padding: "12px 20px", borderTop: `1px solid ${C.border}`, background: "#F8FAFC" }}>
          <button type="button" className="ha-btn ha-btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="submit" className="ha-btn" disabled={busy}
            style={{ background: "#D97706", color: "#fff", border: "1px solid #D97706", display: "inline-flex", alignItems: "center", gap: 6 }}>
            {busy ? <><RefreshCw size={14} /> Saving…</> : <><PauseCircle size={14} /> Put on hold</>}
          </button>
        </div>
      </form>
    </div>
  );
}

export default function ActiveLeadsPage() {
  const navigate = useNavigate();
  const { isAdmin } = useTenant();
  const [leads, setLeads] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  // "Hold": the lead whose comment dialog is open, its request state; "Make active"
  // in flight (lead id); and the toast.
  const [holding, setHolding] = useState(null);
  const [holdBusy, setHoldBusy] = useState(false);
  const [holdError, setHoldError] = useState("");
  const [activatingId, setActivatingId] = useState(null);
  const [toast, setToast] = useState("");
  useEffect(() => {
    if (!toast) return undefined;
    const t = setTimeout(() => setToast(""), 5000);
    return () => clearTimeout(t);
  }, [toast]);

  const replaceLead = (updated) => setLeads((prev) => prev.map((l) => (l.id === updated.id ? updated : l)));
  const closeHold = useCallback(() => { setHolding(null); setHoldError(""); }, []);
  async function submitHold(comment) {
    const lead = holding;
    setHoldBusy(true);
    setHoldError("");
    try {
      replaceLead(await holdActiveLead(lead.id, comment));
      setHolding(null);
      setToast(`${lead.job_title || "Lead"} is on hold`);
    } catch (err) {
      setHoldError(err?.message || "Couldn't put this lead on hold. Try again.");
    } finally {
      setHoldBusy(false);
    }
  }
  async function makeActive(lead) {
    setActivatingId(lead.id);
    try {
      replaceLead(await activateActiveLead(lead.id));
      setToast(`${lead.job_title || "Lead"} is active again`);
    } catch (err) {
      setToast(err?.message || "Couldn't make this lead active. Try again.");
    } finally {
      setActivatingId(null);
    }
  }

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const res = await getActiveLeads();
      setLeads(res?.items || []);
    } catch (err) {
      setError(err?.message || "Couldn't load active leads.");
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  const stats = useMemo(() => {
    let demand = 0, soon = 0, late = 0;
    for (const l of leads) {
      demand += l.demand_count || 0;
      const days = l.due_date ? daysUntil(l.due_date) : null;
      if (days !== null && days < 0) late += 1;
      else if (days !== null && days <= 7) soon += 1;
    }
    return { total: leads.length, demand, soon, late };
  }, [leads]);

  const goBack = () => ((window.history.state?.idx ?? 0) > 0 ? navigate(-1) : navigate("/library"));
  const colCount = isAdmin ? 8 : 7;

  return (
    <main className="ha-main">
      <div className="ha-pagehead">
        <div className="ha-pagehead-titles">
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <button className="ha-btn ha-btn-secondary" onClick={goBack}
              style={{ display: "inline-flex", alignItems: "center", gap: 6, height: 34, padding: "0 14px" }}>
              <ArrowLeft size={15} /> Back
            </button>
            <h1>Active Leads</h1>
          </div>
          <p className="ha-sub">
            {loading && !leads.length ? "Loading…" : leads.length
              ? `${stats.total} lead${stats.total === 1 ? "" : "s"} in delivery · ${stats.demand} open position${stats.demand === 1 ? "" : "s"}`
              : "Converted jobs with a demand count and a delivery date"}
          </p>
        </div>
        <div className="ha-pagehead-actions">
          <button className="ha-btn ha-btn-secondary" onClick={load} disabled={loading}
            style={{ display: "inline-flex", alignItems: "center", gap: 6, height: 34, padding: "0 14px" }}>
            <RefreshCw size={14} /> Refresh
          </button>
        </div>
      </div>

      <div className="ha-pagebody">
        {error && <div className="ha-errbanner">{error}</div>}

        <div className="ha-runstats">
          {[
            { key: "total", value: stats.total, label: "Active leads", color: C.primary },
            { key: "demand", value: stats.demand, label: "Open demand", color: C.text },
            { key: "soon", value: stats.soon, label: "Due in 7 days", color: "#B45309" },
            { key: "late", value: stats.late, label: "Overdue", color: "#DC2626" },
          ].map((card) => (
            <div key={card.key} className="ha-runstat">
              <b style={{ color: card.color }}>{card.value}</b><span>{card.label}</span>
            </div>
          ))}
        </div>

        <div className="ha-card" style={{ overflow: "hidden" }}>
          <div className="ha-table-scroll">
            <table className="ha-table" style={{ minWidth: isAdmin ? 1180 : 1040 }}>
              <thead className="ha-thead">
                <tr>
                  <th className="ha-th" style={{ width: "26%" }}>Job · Company</th>
                  <th className="ha-th" style={{ width: "13%" }}>POC</th>
                  <th className="ha-th" style={{ width: "8%", textAlign: "center" }}>Demand</th>
                  <th className="ha-th" style={{ width: "13%" }}>Due date</th>
                  <th className="ha-th" style={{ width: "12%" }}>Status</th>
                  <th className="ha-th" style={{ width: "10%" }}>Converted</th>
                  {isAdmin && <th className="ha-th" style={{ width: "10%" }}>Converted by</th>}
                  <th className="ha-th" style={{ width: "8%" }}>Action</th>
                </tr>
              </thead>
              <tbody>
                {loading && !leads.length && (
                  <tr><td className="ha-td" colSpan={colCount} style={{ textAlign: "center", padding: "48px 16px", color: "#94A3B8" }}>
                    Loading active leads…
                  </td></tr>
                )}
                {!loading && !leads.length && !error && (
                  <tr><td className="ha-td" colSpan={colCount} style={{ textAlign: "center", padding: "56px 16px", color: C.textSoft }}>
                    <TrendingUp size={34} color={C.primary} style={{ opacity: 0.5 }} />
                    <div style={{ margin: "10px 0 4px", fontWeight: 600, color: C.text, fontSize: 15 }}>No active leads yet</div>
                    <div style={{ fontSize: 13 }}>Convert a job from My Workspace to start tracking its demand and due date.</div>
                  </td></tr>
                )}
                {leads.map((l) => {
                  const due = l.due_date ? dueInfo(l.due_date) : null;
                  const tone = due ? TONES[due.tone] : null;
                  const href = "/jobs/" + encodeURIComponent(l.job_id);
                  return (
                    <tr key={l.id} className="ha-row">
                      <td className="ha-td">
                        <a className="ha-link" {...linkProps(href, () => navigate(href, { state: { from: "/active-leads" } }))}>
                          {l.job_title || "(job removed)"}
                        </a>
                        <div style={{ fontSize: 12.5, color: C.textSoft, marginTop: 3, display: "flex", alignItems: "center", gap: 8 }}>
                          <span>{l.company || "—"}</span>
                          {l.source && <SourceChip source={l.source} />}
                        </div>
                      </td>
                      <td className="ha-td" style={{ color: l.poc ? C.text : "#94A3B8" }}>{l.poc || "—"}</td>
                      <td className="ha-td" style={{ textAlign: "center" }}>
                        <span style={{ fontSize: 15, fontWeight: 700, fontVariantNumeric: "tabular-nums", color: C.text }}>{l.demand_count}</span>
                      </td>
                      <td className="ha-td">
                        {due ? (
                          <span style={{ display: "inline-block", padding: "2px 9px", borderRadius: 6, fontSize: 12.5, fontWeight: 600, whiteSpace: "nowrap", color: tone.color, background: tone.bg }}>
                            {due.text}
                          </span>
                        ) : "—"}
                      </td>
                      <td className="ha-td"><StatusCell lead={l} /></td>
                      <td className="ha-td" style={{ color: C.textSoft, whiteSpace: "nowrap" }}>{fmtDate(l.created_at)}</td>
                      {isAdmin && <td className="ha-td" style={{ color: C.text }}>{l.converted_by_name || "—"}</td>}
                      <td className="ha-td">
                        {l.can_revert && (l.status === "hold" ? (
                          <button type="button" className="ha-convert-btn"
                            title="Take this lead off hold"
                            disabled={activatingId === l.id}
                            onClick={() => makeActive(l)}
                            style={{ borderColor: "#A7F3D0", background: "#ECFDF3", color: "#047857" }}>
                            <PlayCircle size={13} /> {activatingId === l.id ? "Activating…" : "Make active"}
                          </button>
                        ) : (
                          <button type="button" className="ha-convert-btn"
                            title="Put this lead on hold (a comment is required)"
                            onClick={() => { setHoldError(""); setHolding(l); }}
                            style={{ borderColor: "#FDE68A", background: "#FFFBEB", color: "#B45309" }}>
                            <PauseCircle size={13} /> Hold
                          </button>
                        ))}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>
      {holding && (
        <HoldModal lead={holding} busy={holdBusy} error={holdError}
          onSubmit={submitHold} onClose={closeHold} />
      )}
      {toast && (
        <div role="status" style={{
          position: "fixed", left: "50%", bottom: 26, transform: "translateX(-50%)", zIndex: 1100,
          background: "#0F2A4A", color: "#fff", borderRadius: 10, padding: "12px 16px",
          display: "flex", alignItems: "center", gap: 14, fontSize: 13.5,
          boxShadow: "0 10px 30px rgba(15,23,42,.35)",
        }}>
          <span>{toast}</span>
        </div>
      )}
    </main>
  );
}
