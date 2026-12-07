import { useEffect, useRef, useState } from "react";
import { X, TrendingUp, RefreshCw, AlertCircle } from "lucide-react";
import { convertJobToLead } from "../api";
import { GLASS_MODAL, GLASS_BTN, GLASS_INPUT, GLASS_INPUT_FOCUS } from "../theme";

/* My Workspace "Convert": asks for the demand count (positions, 1+) and the due
 * date (today or later), both required, then POST /jobs/{id}/convert-lead. On
 * success the job leaves My Workspace and shows on the Active Leads page.
 * Styling uses the `clm-` prefix (same look as AddJobModal). */

const styles = `
.clm-overlay { position: fixed; inset: 0; background: rgba(15,23,42,.45); -webkit-backdrop-filter: blur(4px); backdrop-filter: blur(4px); display: flex; align-items: center; justify-content: center; padding: 24px; z-index: 1000; }
.clm-card { width: 100%; max-width: 480px; max-height: calc(100vh - 48px); ${GLASS_MODAL} border-radius: 12px; display: flex; flex-direction: column; overflow: hidden; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #1E293B; }
.clm-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; padding: 16px 22px; border-bottom: 1px solid #E2E8F0; }
.clm-title { display: inline-flex; align-items: center; gap: 8px; font-size: 15px; font-weight: 600; }
.clm-sub { margin: 3px 0 0; font-size: 12.5px; color: #64748B; }
.clm-close { width: 30px; height: 30px; flex: none; border: none; background: transparent; border-radius: 6px; color: #64748B; display: flex; align-items: center; justify-content: center; cursor: pointer; }
.clm-close:hover { background: #F1F5F9; color: #1E293B; }
.clm-body { padding: 18px 22px; display: flex; flex-direction: column; gap: 14px; overflow-y: auto; }
.clm-ctx { background: #EFF6FF; border: 1px solid #BFDBFE; border-radius: 8px; padding: 10px 12px; }
.clm-ctx b { display: block; font-size: 13.5px; }
.clm-ctx span { font-size: 12.5px; color: #64748B; }
.clm-field { display: flex; flex-direction: column; gap: 5px; }
.clm-label { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: #94A3B8; }
.clm-req { color: #DC2626; }
.clm-input { width: 100%; ${GLASS_INPUT} border-radius: 8px; padding: 9px 11px; font-size: 13.5px; color: #1E293B; font-family: inherit; box-sizing: border-box; }
.clm-input:focus { outline: none; border-color: #2563EB; box-shadow: 0 0 0 3px rgba(37,99,235,.12); ${GLASS_INPUT_FOCUS} }
.clm-field.bad .clm-input { border-color: #DC2626; background: #FEF2F2; }
.clm-hint { font-size: 12px; color: #DC2626; }
.clm-err { display: flex; align-items: center; gap: 7px; font-size: 12.5px; border-radius: 8px; padding: 8px 11px; background: #FEF2F2; border: 1px solid #FCA5A5; color: #B91C1C; }
.clm-foot { display: flex; justify-content: flex-end; gap: 8px; padding: 13px 22px; border-top: 1px solid rgba(226,232,240,.9); background: rgba(248,250,252,.8); }
.clm-btn { display: inline-flex; align-items: center; gap: 6px; border-radius: 8px; font-size: 13px; font-weight: 600; padding: 9px 14px; cursor: pointer; font-family: inherit; border: 1px solid transparent; }
.clm-btn:disabled { opacity: .5; cursor: not-allowed; }
.clm-ghost { ${GLASS_BTN} color: #475569; }
.clm-ghost:hover:not(:disabled) { background: rgba(255,255,255,.95); border-color: #CBD5E1; color: #1E293B; }
.clm-primary { background: #2563EB; color: #fff; }
.clm-primary:hover:not(:disabled) { background: #1E40AF; }
.clm-spin { animation: clm-rotate .8s linear infinite; }
@keyframes clm-rotate { to { transform: rotate(360deg); } }
@media (max-width: 640px) { .clm-overlay { padding: 0; align-items: flex-end; } .clm-card { max-width: 100%; border-radius: 12px 12px 0 0; } }
`;

/** Today as "YYYY-MM-DD" in the user's local time zone (the date input's format). */
export function todayIso() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

/**
 * @param {object} props
 * @param {object} props.job - the workspace row (id, title, company).
 * @param {string} [props.pocName] - the row's POC, shown under the job.
 * @param {(lead: object) => void} props.onConverted - called with the created lead.
 * @param {() => void} props.onClose
 */
export default function ConvertLeadModal({ job, pocName = "", onConverted, onClose }) {
  const [count, setCount] = useState("");
  const [due, setDue] = useState("");
  const [touched, setTouched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const countRef = useRef(null);
  const dueRef = useRef(null);
  const minDate = todayIso();

  useEffect(() => { countRef.current?.focus(); }, []);
  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape" && !busy) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onClose]);

  const n = Number(count);
  const countOk = count !== "" && Number.isInteger(n) && n >= 1;
  // ISO dates compare correctly as strings.
  const dueOk = !!due && due >= minDate;

  async function submit(e) {
    e?.preventDefault();
    setTouched(true);
    if (!countOk) { countRef.current?.focus(); return; }
    if (!dueOk) { dueRef.current?.focus(); return; }
    setBusy(true);
    setError("");
    try {
      const lead = await convertJobToLead(job.id, { demandCount: n, dueDate: due });
      onConverted(lead);
    } catch (err) {
      setError(err?.message || "Couldn't convert this job. Try again.");
      setBusy(false);
    }
  }

  return (
    <div className="clm-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <style>{styles}</style>
      <form className="clm-card" role="dialog" aria-modal="true" aria-labelledby="clm-title" onSubmit={submit} noValidate>
        <div className="clm-head">
          <div>
            <div className="clm-title" id="clm-title"><TrendingUp size={16} color="#2563EB" /> Convert to active lead</div>
            <p className="clm-sub">Both fields are required.</p>
          </div>
          <button type="button" className="clm-close" onClick={onClose} disabled={busy} aria-label="Close"><X size={18} /></button>
        </div>
        <div className="clm-body">
          <div className="clm-ctx">
            <b>{job.title}</b>
            <span>{job.company}{pocName ? ` · ${pocName}` : ""}</span>
          </div>
          <label className={"clm-field" + (touched && !countOk ? " bad" : "")}>
            <span className="clm-label">Demand count<span className="clm-req"> *</span></span>
            <input ref={countRef} className="clm-input" type="number" min="1" step="1" inputMode="numeric"
              placeholder="How many positions" value={count} onChange={(e) => setCount(e.target.value)} disabled={busy} />
            {touched && !countOk && <span className="clm-hint">Enter the number of positions — 1 or more.</span>}
          </label>
          <label className={"clm-field" + (touched && !dueOk ? " bad" : "")}>
            <span className="clm-label">Due date<span className="clm-req"> *</span></span>
            <input ref={dueRef} className="clm-input" type="date" min={minDate}
              value={due} onChange={(e) => setDue(e.target.value)} disabled={busy} />
            {touched && !dueOk && <span className="clm-hint">Pick the delivery date. It cannot be in the past.</span>}
          </label>
          {error && <div className="clm-err"><AlertCircle size={14} /> {error}</div>}
        </div>
        <div className="clm-foot">
          <button type="button" className="clm-btn clm-ghost" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="submit" className="clm-btn clm-primary" disabled={busy}>
            {busy ? <><RefreshCw size={14} className="clm-spin" /> Converting…</> : "Convert to lead"}
          </button>
        </div>
      </form>
    </div>
  );
}
