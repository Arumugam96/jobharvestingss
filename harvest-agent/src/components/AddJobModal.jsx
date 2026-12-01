import { useEffect, useRef, useState } from "react";
import { X, Plus, RefreshCw, AlertCircle, CheckCircle2, ExternalLink } from "lucide-react";
import { createManualJob, ApiError } from "../api";
import { GLASS_MODAL, GLASS_BTN, GLASS_INPUT, GLASS_INPUT_FOCUS } from "../theme";

/* "Add job" for My Workspace (admins + business leads): a hand-filled job is
 * created via POST /jobs/manual with source "Manual" and assigned to the caller.
 * Only title + company are required. A job link that already exists comes back
 * as 409 with the existing job's id, offered as "Open existing job".
 * Styling uses the `ajm-` prefix (same look as EditJobModal). */

// Mirror of the backend's accepted values (manual_job_routes.WORK_MODES,
// job_edit_routes.HIRING_ENTITIES).
const WORK_MODE_OPTIONS = [
  ["not_specified", "Not specified"], ["remote", "Remote"], ["hybrid", "Hybrid"], ["onsite", "On-site"],
];
const HIRING_ENTITY_OPTIONS = ["Direct Client", "GCC", "Staffing Firm", "Ambiguous"];

const EMPTY = {
  job_title: "", company: "", location: "", work_mode: "not_specified", hiring_entity: "",
  experience: "", salary: "", employment_type: "", job_url: "", skills: "", job_description: "",
  job_poster_name: "", job_poster_designation: "", email_id: "", contact_number: "",
};

const styles = `
.ajm-overlay { position: fixed; inset: 0; background: rgba(15,23,42,.45); -webkit-backdrop-filter: blur(4px); backdrop-filter: blur(4px); display: flex; align-items: center; justify-content: center; padding: 24px; z-index: 1000; }
.ajm-card { width: 100%; max-width: 820px; max-height: calc(100vh - 48px); ${GLASS_MODAL} border-radius: 12px; display: flex; flex-direction: column; overflow: hidden; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #1E293B; }
.ajm-head { display: flex; align-items: center; justify-content: space-between; padding: 16px 22px; border-bottom: 1px solid #E2E8F0; }
.ajm-title { display: inline-flex; align-items: center; gap: 8px; font-size: 15px; font-weight: 600; }
.ajm-close { width: 30px; height: 30px; border: none; background: transparent; border-radius: 6px; color: #64748B; display: flex; align-items: center; justify-content: center; cursor: pointer; }
.ajm-close:hover { background: #F1F5F9; color: #1E293B; }
.ajm-body { padding: 18px 22px; display: grid; grid-template-columns: 1fr 1fr; gap: 12px 14px; overflow-y: auto; }
.ajm-field { display: flex; flex-direction: column; gap: 5px; min-width: 0; }
.ajm-field.full { grid-column: 1 / -1; }
.ajm-label { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: #94A3B8; }
.ajm-req { color: #2563EB; }
.ajm-input, .ajm-select, .ajm-text { width: 100%; ${GLASS_INPUT} border-radius: 8px; padding: 9px 11px; font-size: 13.5px; color: #1E293B; font-family: inherit; box-sizing: border-box; }
.ajm-text { min-height: 96px; resize: vertical; }
.ajm-select { cursor: pointer; }
.ajm-input:focus, .ajm-select:focus, .ajm-text:focus { outline: none; border-color: #2563EB; box-shadow: 0 0 0 3px rgba(37,99,235,.12); ${GLASS_INPUT_FOCUS} }
.ajm-group { grid-column: 1 / -1; font-size: 12.5px; font-weight: 600; color: #334155; border-top: 1px solid #E2E8F0; padding-top: 12px; margin-top: 2px; }
.ajm-group span { font-weight: 400; color: #64748B; }
.ajm-msg { grid-column: 1 / -1; display: flex; align-items: center; gap: 7px; flex-wrap: wrap; font-size: 12.5px; border-radius: 8px; padding: 8px 11px; }
.ajm-err { background: #FEF2F2; border: 1px solid #FCA5A5; color: #B91C1C; }
.ajm-ok { background: #ECFDF5; border: 1px solid #6EE7B7; color: #047857; }
.ajm-link { border: none; background: transparent; color: inherit; font: inherit; font-weight: 600; text-decoration: underline; cursor: pointer; display: inline-flex; align-items: center; gap: 4px; padding: 0; }
.ajm-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; padding: 13px 22px; border-top: 1px solid rgba(226,232,240,.9); background: rgba(248,250,252,.8); }
.ajm-more { display: flex; align-items: center; gap: 7px; font-size: 13px; color: #475569; cursor: pointer; }
.ajm-more input { accent-color: #2563EB; cursor: pointer; }
.ajm-btns { display: flex; gap: 8px; margin-left: auto; }
.ajm-fbtn { display: inline-flex; align-items: center; gap: 6px; border-radius: 8px; font-size: 13px; font-weight: 600; padding: 9px 14px; cursor: pointer; font-family: inherit; border: 1px solid transparent; }
.ajm-fbtn:disabled { opacity: .5; cursor: not-allowed; }
.ajm-ghost { ${GLASS_BTN} color: #475569; }
.ajm-ghost:hover:not(:disabled) { background: rgba(255,255,255,.95); border-color: #CBD5E1; color: #1E293B; }
.ajm-primary { background: #2563EB; color: #fff; }
.ajm-primary:hover:not(:disabled) { background: #1E40AF; }
.ajm-spin { animation: ajm-rotate .8s linear infinite; }
@keyframes ajm-rotate { to { transform: rotate(360deg); } }
@media (max-width: 640px) { .ajm-overlay { padding: 0; align-items: flex-end; } .ajm-card { max-width: 100%; border-radius: 12px 12px 0 0; } .ajm-body { grid-template-columns: 1fr; } }
`;

/** Request body from the form: trimmed strings, skills split on commas/new lines. */
function toBody(form) {
  const body = {};
  Object.entries(form).forEach(([k, v]) => { body[k] = typeof v === "string" ? v.trim() : v; });
  body.skills = form.skills.split(/[,\n]/).map((s) => s.trim()).filter(Boolean);
  return body;
}

/**
 * Modal that adds one job by hand to My Workspace (POST /jobs/manual).
 * @param {object} props
 * @param {(job: object) => void} props.onAdded called with the API job view after each save
 * @param {(jobId: string) => void} props.onOpenJob opens an existing job (duplicate link)
 * @param {() => void} props.onClose
 */
export default function AddJobModal({ onAdded = () => {}, onOpenJob = () => {}, onClose = () => {} }) {
  const [form, setForm] = useState(EMPTY);
  const [addAnother, setAddAnother] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [existingId, setExistingId] = useState("");
  const [added, setAdded] = useState("");
  const titleRef = useRef(null);

  useEffect(() => { titleRef.current?.focus(); }, []);
  useEffect(() => {
    /** Closes the modal on Escape unless a save is in flight. */
    const onKey = (e) => { if (e.key === "Escape" && !busy) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, busy]);

  const set = (key) => (e) => {
    setForm((f) => ({ ...f, [key]: e.target.value }));
    if (error) { setError(""); setExistingId(""); }
  };

  const canSave = form.job_title.trim() && form.company.trim();

  /** POST the job; closes (or resets for the next one) on success, else shows the error. */
  const save = async (e) => {
    e?.preventDefault();
    if (busy) return;
    if (!canSave) { setError("Enter a job title and company."); return; }
    setBusy(true);
    setError("");
    setExistingId("");
    setAdded("");
    try {
      const res = await createManualJob(toBody(form));
      onAdded(res.job);
      if (addAnother) {
        setAdded(`Added "${res.job.job_title}" at ${res.job.company}.`);
        // Keep company-level context for the next job from the same client.
        setForm((f) => ({ ...EMPTY, company: f.company, location: f.location, hiring_entity: f.hiring_entity,
          job_poster_name: f.job_poster_name, job_poster_designation: f.job_poster_designation,
          email_id: f.email_id, contact_number: f.contact_number }));
        titleRef.current?.focus();
      } else {
        onClose();
      }
    } catch (err) {
      const detail = err instanceof ApiError ? err.body?.detail : null;
      if (err instanceof ApiError && err.status === 409 && detail?.existing_job_id) {
        setError(detail.message || "A job with this link already exists.");
        setExistingId(detail.existing_job_id);
      } else {
        setError(err instanceof ApiError ? err.message : "Something went wrong. Please try again.");
      }
    } finally {
      setBusy(false);
    }
  };

  const field = (key, label, { full = false, req = false, ...rest } = {}) => (
    <label className={"ajm-field" + (full ? " full" : "")}>
      <span className="ajm-label">{label}{req && <span className="ajm-req"> *</span>}</span>
      <input className="ajm-input" value={form[key]} onChange={set(key)} ref={key === "job_title" ? titleRef : undefined} {...rest} />
    </label>
  );

  return (
    <div className="ajm-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <style>{styles}</style>
      <form className="ajm-card" role="dialog" aria-modal="true" aria-label="Add job" onSubmit={save}>
        <div className="ajm-head">
          <span className="ajm-title"><Plus size={16} /> Add job to My Workspace</span>
          <button type="button" className="ajm-close" onClick={onClose} disabled={busy} aria-label="Close"><X size={17} /></button>
        </div>

        <div className="ajm-body">
          {field("job_title", "Job title", { full: true, req: true, maxLength: 500, placeholder: "e.g. Senior Data Engineer" })}
          {field("company", "Company", { req: true, maxLength: 500 })}
          {field("location", "Location", { maxLength: 500, placeholder: "City, State, Country" })}
          <label className="ajm-field">
            <span className="ajm-label">Work mode</span>
            <select className="ajm-select" value={form.work_mode} onChange={set("work_mode")}>
              {WORK_MODE_OPTIONS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
            </select>
          </label>
          <label className="ajm-field">
            <span className="ajm-label">Hiring entity</span>
            <select className="ajm-select" value={form.hiring_entity} onChange={set("hiring_entity")}>
              <option value="">Unclassified</option>
              {HIRING_ENTITY_OPTIONS.map((v) => <option key={v} value={v}>{v}</option>)}
            </select>
          </label>
          {field("experience", "Experience", { maxLength: 200, placeholder: "e.g. 6-9 years" })}
          {field("salary", "Salary", { maxLength: 200, placeholder: "e.g. 25-35 LPA" })}
          {field("employment_type", "Employment type", { maxLength: 100, placeholder: "e.g. Full-time, Contract" })}
          {field("job_url", "Job link", { type: "url", maxLength: 2000, placeholder: "https://…" })}
          {field("skills", "Skills", { full: true, placeholder: "Comma separated, e.g. Azure, PySpark, SQL" })}
          <label className="ajm-field full">
            <span className="ajm-label">Job description</span>
            <textarea className="ajm-text" value={form.job_description} onChange={set("job_description")} maxLength={50000} />
          </label>

          <div className="ajm-group">Point of contact <span>— only details from the posting or the client, never guessed</span></div>
          {field("job_poster_name", "Name", { maxLength: 500 })}
          {field("job_poster_designation", "Designation", { maxLength: 1000 })}
          {field("email_id", "Email", { type: "email", maxLength: 320, placeholder: "name@company.com" })}
          {field("contact_number", "Phone", { type: "tel", maxLength: 50 })}

          {added && !error && <div className="ajm-msg ajm-ok"><CheckCircle2 size={14} /> {added}</div>}
          {error && (
            <div className="ajm-msg ajm-err">
              <AlertCircle size={14} /> {error}
              {existingId && (
                <button type="button" className="ajm-link" onClick={() => onOpenJob(existingId)}>
                  Open existing job <ExternalLink size={12} />
                </button>
              )}
            </div>
          )}
        </div>

        <div className="ajm-foot">
          <label className="ajm-more">
            <input type="checkbox" checked={addAnother} onChange={(e) => setAddAnother(e.target.checked)} />
            Add another after saving
          </label>
          <div className="ajm-btns">
            <button type="button" className="ajm-fbtn ajm-ghost" onClick={onClose} disabled={busy}>Cancel</button>
            <button type="submit" className="ajm-fbtn ajm-primary" disabled={busy || !canSave}>
              {busy ? <RefreshCw size={14} className="ajm-spin" /> : <Plus size={14} />} Add to workspace
            </button>
          </div>
        </div>
      </form>
    </div>
  );
}
