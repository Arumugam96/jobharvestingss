import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ArrowLeft, TrendingUp, RefreshCw, Undo2, X, AlertCircle } from "lucide-react";
import { getActiveLeads, revertActiveLead } from "../api";
import { C } from "../theme";
import { SourceChip } from "../components/ui";
import { linkProps } from "../lib/openLink";
import { useTenant } from "../TenantContext";
import { todayIso } from "../components/ConvertLeadModal";

/* Active Leads (/active-leads): jobs converted from My Workspace with their demand
 * count and due date, soonest due first (GET /jobs/leads/active). Business leads
 * see the leads they converted; admins see every lead, with who converted it.
 * "Move back" (the converter or an admin) deletes the lead after a confirm, and the
 * job shows in My Workspace again. */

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

/** Confirm dialog for "Move back to My Workspace". */
function RevertConfirm({ lead, busy, error, onConfirm, onClose }) {
  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape" && !busy) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onClose]);
  return (
    <div onMouseDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}
      style={{ position: "fixed", inset: 0, background: "rgba(15,23,42,.45)", display: "flex", alignItems: "center", justifyContent: "center", padding: 24, zIndex: 1000 }}>
      <div role="alertdialog" aria-modal="true" aria-labelledby="alp-revert-title"
        style={{ width: "100%", maxWidth: 440, background: "#fff", borderRadius: 12, boxShadow: "0 20px 50px rgba(15,23,42,.3)", overflow: "hidden", color: C.text }}>
        <div style={{ display: "flex", alignItems: "flex-start", gap: 12, padding: "16px 20px", borderBottom: `1px solid ${C.border}` }}>
          <div id="alp-revert-title" style={{ fontSize: 15, fontWeight: 600, display: "inline-flex", alignItems: "center", gap: 8 }}>
            <Undo2 size={16} color={C.primary} /> Move back to My Workspace?
          </div>
          <button type="button" onClick={onClose} disabled={busy} aria-label="Close"
            style={{ marginLeft: "auto", border: "none", background: "transparent", color: C.textSoft, cursor: "pointer", lineHeight: 0, padding: 3 }}>
            <X size={18} />
          </button>
        </div>
        <div style={{ padding: "16px 20px", fontSize: 13.5, lineHeight: 1.5 }}>
          <div style={{ background: C.pale, border: "1px solid #BFDBFE", borderRadius: 8, padding: "10px 12px", marginBottom: 12 }}>
            <b style={{ display: "block" }}>{lead.job_title || "(job removed)"}</b>
            <span style={{ fontSize: 12.5, color: C.textSoft }}>{lead.company} · {lead.demand_count} position{lead.demand_count === 1 ? "" : "s"} · due {fmtDate(lead.due_date)}</span>
          </div>
          This removes the lead and its demand count and due date. The job goes back to My Workspace, where you can convert it again later.
          {error && (
            <div style={{ display: "flex", alignItems: "center", gap: 7, marginTop: 12, fontSize: 12.5, borderRadius: 8, padding: "8px 11px", background: "#FEF2F2", border: "1px solid #FCA5A5", color: "#B91C1C" }}>
              <AlertCircle size={14} /> {error}
            </div>
          )}
        </div>
        <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, padding: "12px 20px", borderTop: `1px solid ${C.border}`, background: "#F8FAFC" }}>
          <button type="button" className="ha-btn ha-btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className="ha-btn" onClick={onConfirm} disabled={busy}
            style={{ background: C.primary, color: "#fff", border: `1px solid ${C.primary}`, display: "inline-flex", alignItems: "center", gap: 6 }}>
            {busy ? <><RefreshCw size={14} /> Moving…</> : <><Undo2 size={14} /> Move back</>}
          </button>
        </div>
      </div>
    </div>
  );
}

export default function ActiveLeadsPage() {
  const navigate = useNavigate();
  const { isAdmin } = useTenant();
  const [leads, setLeads] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  // "Move back": the lead awaiting confirmation, its request state, and the toast.
  const [reverting, setReverting] = useState(null);
  const [revertBusy, setRevertBusy] = useState(false);
  const [revertError, setRevertError] = useState("");
  const [toast, setToast] = useState("");
  useEffect(() => {
    if (!toast) return undefined;
    const t = setTimeout(() => setToast(""), 6000);
    return () => clearTimeout(t);
  }, [toast]);

  const closeRevert = useCallback(() => { setReverting(null); setRevertError(""); }, []);
  async function confirmRevert() {
    const lead = reverting;
    setRevertBusy(true);
    setRevertError("");
    try {
      await revertActiveLead(lead.id);
      setLeads((prev) => prev.filter((l) => l.id !== lead.id));
      setReverting(null);
      setToast(`${lead.job_title || "Job"} moved back to My Workspace`);
    } catch (err) {
      setRevertError(err?.message || "Couldn't move this lead back. Try again.");
    } finally {
      setRevertBusy(false);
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
  const colCount = isAdmin ? 7 : 6;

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
            <table className="ha-table" style={{ minWidth: isAdmin ? 1120 : 980 }}>
              <thead className="ha-thead">
                <tr>
                  <th className="ha-th" style={{ width: 300 }}>Job · Company</th>
                  <th className="ha-th" style={{ width: 170 }}>POC</th>
                  <th className="ha-th" style={{ width: 100 }}>Demand</th>
                  <th className="ha-th" style={{ width: 190 }}>Due date</th>
                  <th className="ha-th" style={{ width: 130 }}>Converted</th>
                  {isAdmin && <th className="ha-th" style={{ width: 150 }}>Converted by</th>}
                  <th className="ha-th" style={{ width: 140 }}>Action</th>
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
                      <td className="ha-td">
                        <span style={{ fontSize: 15, fontWeight: 700, fontVariantNumeric: "tabular-nums", color: C.text }}>{l.demand_count}</span>
                      </td>
                      <td className="ha-td">
                        {due ? (
                          <span style={{ display: "inline-block", padding: "2px 9px", borderRadius: 6, fontSize: 12.5, fontWeight: 600, whiteSpace: "nowrap", color: tone.color, background: tone.bg }}>
                            {due.text}
                          </span>
                        ) : "—"}
                      </td>
                      <td className="ha-td" style={{ color: C.textSoft, whiteSpace: "nowrap" }}>{fmtDate(l.created_at)}</td>
                      {isAdmin && <td className="ha-td" style={{ color: C.text }}>{l.converted_by_name || "—"}</td>}
                      <td className="ha-td">
                        {l.can_revert && (
                          <button type="button" className="ha-convert-btn"
                            title="Cancel this lead and move the job back to My Workspace"
                            onClick={() => { setRevertError(""); setReverting(l); }}>
                            <Undo2 size={13} /> Move back
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>
      {reverting && (
        <RevertConfirm lead={reverting} busy={revertBusy} error={revertError}
          onConfirm={confirmRevert} onClose={closeRevert} />
      )}
      {toast && (
        <div role="status" style={{
          position: "fixed", left: "50%", bottom: 26, transform: "translateX(-50%)", zIndex: 1100,
          background: "#0F2A4A", color: "#fff", borderRadius: 10, padding: "12px 16px",
          display: "flex", alignItems: "center", gap: 14, fontSize: 13.5,
          boxShadow: "0 10px 30px rgba(15,23,42,.35)",
        }}>
          <span>{toast}</span>
          <button type="button" onClick={() => { setToast(""); navigate("/library"); }}
            style={{ background: "none", border: "none", color: "#93C5FD", fontWeight: 700, fontSize: 13.5, padding: 0, cursor: "pointer", fontFamily: "inherit" }}>
            Open My Workspace
          </button>
        </div>
      )}
    </main>
  );
}
