import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ArrowLeft, TrendingUp, RefreshCw } from "lucide-react";
import { getActiveLeads } from "../api";
import { C } from "../theme";
import { SourceChip } from "../components/ui";
import { linkProps } from "../lib/openLink";
import { useTenant } from "../TenantContext";
import { todayIso } from "../components/ConvertLeadModal";

/* Active Leads (/active-leads): jobs converted from My Workspace with their demand
 * count and due date, soonest due first (GET /jobs/leads/active). Business leads
 * see the leads they converted; admins see every lead, with who converted it. */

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

export default function ActiveLeadsPage() {
  const navigate = useNavigate();
  const { isAdmin } = useTenant();
  const [leads, setLeads] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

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
  const colCount = isAdmin ? 6 : 5;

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
            <table className="ha-table" style={{ minWidth: isAdmin ? 980 : 840 }}>
              <thead className="ha-thead">
                <tr>
                  <th className="ha-th" style={{ width: 300 }}>Job · Company</th>
                  <th className="ha-th" style={{ width: 170 }}>POC</th>
                  <th className="ha-th" style={{ width: 100 }}>Demand</th>
                  <th className="ha-th" style={{ width: 190 }}>Due date</th>
                  <th className="ha-th" style={{ width: 130 }}>Converted</th>
                  {isAdmin && <th className="ha-th" style={{ width: 150 }}>Converted by</th>}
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
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </main>
  );
}
