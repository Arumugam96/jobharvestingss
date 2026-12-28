import { useEffect, useState } from "react";
import { X, Check, UserPlus, Lock, UserMinus, RefreshCw, AlertCircle, Users, Search } from "lucide-react";
import { assignJob, assignJobToLead, unassignJob, getMe, getPhoneLogAssignees, ApiError } from "../api";
import { GLASS_MODAL, GLASS_BTN, GLASS_INPUT, GLASS_INPUT_FOCUS } from "../theme";

/* "Self-assign" for a Harvested Jobs row (the Action column). A user claims a
 * job for themselves with an optional comment; from then on only they can open
 * it or run outreach on it — the backend enforces that (403 on job detail and
 * every outreach endpoint), the table mirrors it by locking the row for
 * everyone else. The assignee can update the comment or release the job.
 * Admins also get "Assign to BL" on LinkedIn Feed rows (while feed round-robin is
 * off): AssignToLeadModal hands the lead to one of the workspace's Business Leads.
 * Styling uses the `ajm-` prefix. */

// The logged-in user's email, fetched once per page load and shared by every row.
// Once known it's cached so later mounts (e.g. the job detail page) start with it
// instead of flashing the "still loading → locked" state.
let mePromise = null;
let meEmail = "";
/**
 * Hook returning the logged-in user's email via GET /auth/me (getMe). The request
 * is made once per page load and shared through the module-level `mePromise`;
 * a failed request is cleared so the next mount retries.
 * @returns {string} The email, or "" until it is known.
 */
export function useCurrentUserEmail() {
  const [email, setEmail] = useState(meEmail);
  useEffect(() => {
    let cancelled = false;
    if (!mePromise) mePromise = getMe().catch(() => { mePromise = null; return null; });
    mePromise.then((me) => {
      if (me?.email) meEmail = me.email;
      if (!cancelled && me?.email) setEmail(me.email);
    });
    return () => { cancelled = true; };
  }, []);
  return email;
}

// True when the job is held by someone other than the current user. While
// `myEmail` is still loading ("" until GET /auth/me resolves) any assigned job
// counts as locked — the owner briefly sees their own row locked rather than
// everyone else briefly seeing someone else's job as open.
export const isAssignedToOther = (assignedTo, myEmail) =>
  !!assignedTo && (!myEmail || (assignedTo.email || "").toLowerCase() !== myEmail.toLowerCase());

/** Up to two uppercase initials from a person's name, for the avatar circle ("?" when empty). */
const initials = (name) =>
  (name || "?").split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join("");

/** Formats an ISO timestamp as a locale medium date + short time; "" if formatting throws. */
const fmtTime = (iso) => {
  try { return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }); } catch { return ""; }
};

const styles = `
.ajm-btn { display: inline-flex; align-items: center; gap: 5px; height: 28px; padding: 0 10px; border-radius: 999px; border: 1px solid #93C5FD; background: rgba(255,255,255,.85); color: #2563EB; font-size: 12px; font-weight: 600; cursor: pointer; white-space: nowrap; font-family: inherit; }
.ajm-btn:hover { background: #EFF4FF; }
.ajm-btn:focus-visible, .ajm-chip:focus-visible { outline: 2px solid #2563EB; outline-offset: 2px; }
.ajm-chip { display: inline-flex; align-items: center; gap: 6px; max-width: 100%; height: 28px; padding: 0 10px 0 3px; border-radius: 999px; border: 1px solid; font-size: 12px; font-weight: 600; white-space: nowrap; font-family: inherit; }
.ajm-chip.mine { background: #ECFDF5; border-color: #86EFAC; color: #047857; cursor: pointer; }
.ajm-chip.mine:hover { background: #D1FAE5; }
.ajm-chip.other { background: #F8FAFC; border-color: #E2E8F0; color: #475569; cursor: default; }
.ajm-chip.other.admin { cursor: pointer; }
.ajm-chip.other.admin:hover { background: #FEF2F2; border-color: #FCA5A5; color: #B91C1C; }
.ajm-chip span.nm { overflow: hidden; text-overflow: ellipsis; }
.ajm-stack { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; }
.ajm-btn.lead { background: #2563EB; border-color: #2563EB; color: #fff; }
.ajm-btn.lead:hover { background: #1E40AF; border-color: #1E40AF; }
.ajm-link { border: none; background: none; padding: 0; font: inherit; font-size: 12px; font-weight: 600; color: #2563EB; text-decoration: underline; text-underline-offset: 2px; cursor: pointer; }
.ajm-link:hover { color: #1E40AF; }
.ajm-link.danger { color: #B91C1C; }
.ajm-link.danger:hover { color: #7F1D1D; }
.ajm-link:focus-visible { outline: 2px solid #2563EB; outline-offset: 2px; border-radius: 3px; }
.ajm-search { position: relative; }
.ajm-search svg { position: absolute; left: 10px; top: 50%; transform: translateY(-50%); color: #94A3B8; pointer-events: none; }
.ajm-search input { width: 100%; box-sizing: border-box; ${GLASS_INPUT} border-radius: 8px; padding: 8px 12px 8px 32px; font-size: 13.5px; color: #1E293B; font-family: inherit; }
.ajm-search input:focus { outline: none; border-color: #2563EB; box-shadow: 0 0 0 3px rgba(37,99,235,.12); ${GLASS_INPUT_FOCUS} }
.ajm-leads { border: 1px solid #E2E8F0; border-radius: 8px; max-height: 220px; overflow-y: auto; background: #fff; }
.ajm-lead { display: flex; align-items: center; gap: 10px; width: 100%; padding: 8px 12px; border: none; border-bottom: 1px solid #EEF2F6; background: transparent; font: inherit; font-size: 13px; color: #1E293B; text-align: left; cursor: pointer; }
.ajm-lead:last-child { border-bottom: none; }
.ajm-lead:hover { background: #F8FAFC; }
.ajm-lead.on { background: #EFF4FF; }
.ajm-lead.on .ajm-av { background: #2563EB !important; }
.ajm-lead small { display: block; font-size: 11.5px; color: #64748B; }
.ajm-lead .who { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.ajm-radio { flex: none; width: 14px; height: 14px; border-radius: 50%; border: 1.5px solid #94A3B8; background: #fff; box-sizing: border-box; }
.ajm-lead.on .ajm-radio { border: 4px solid #2563EB; }
.ajm-empty { padding: 12px; font-size: 12.5px; color: #64748B; }
.ajm-av { flex: none; width: 22px; height: 22px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; font-size: 10px; font-weight: 700; color: #fff; }
.ajm-locked > td:not(.ajm-action):not(.ajm-keep) { opacity: .55; }
.ajm-overlay { position: fixed; inset: 0; background: rgba(15,23,42,.45); -webkit-backdrop-filter: blur(4px); backdrop-filter: blur(4px); display: flex; align-items: center; justify-content: center; padding: 24px; z-index: 1000; }
.ajm-card { width: 100%; max-width: 440px; ${GLASS_MODAL} border-radius: 12px; display: flex; flex-direction: column; overflow: hidden; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #1E293B; }
.ajm-head { display: flex; align-items: center; justify-content: space-between; padding: 16px 22px; border-bottom: 1px solid #E2E8F0; }
.ajm-title { font-size: 15px; font-weight: 600; }
.ajm-close { width: 30px; height: 30px; border: none; background: transparent; border-radius: 6px; color: #64748B; display: flex; align-items: center; justify-content: center; cursor: pointer; }
.ajm-close:hover { background: #F1F5F9; color: #1E293B; }
.ajm-body { padding: 18px 22px; display: flex; flex-direction: column; gap: 12px; }
.ajm-job strong { display: block; font-size: 14.5px; font-weight: 600; }
.ajm-job span { font-size: 12.5px; color: #64748B; }
.ajm-info { font-size: 12.5px; color: #475569; background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 8px; padding: 9px 11px; display: flex; gap: 8px; align-items: flex-start; }
.ajm-label { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: #94A3B8; }
.ajm-label i { text-transform: none; letter-spacing: 0; font-weight: 400; font-style: normal; }
.ajm-textarea { width: 100%; min-height: 84px; ${GLASS_INPUT} border-radius: 8px; padding: 10px 12px; font-size: 13.5px; line-height: 1.5; color: #1E293B; font-family: inherit; resize: vertical; box-sizing: border-box; }
.ajm-textarea:focus { outline: none; border-color: #2563EB; box-shadow: 0 0 0 3px rgba(37,99,235,.12); ${GLASS_INPUT_FOCUS} }
.ajm-err { display: flex; align-items: center; gap: 7px; font-size: 12.5px; border-radius: 8px; padding: 8px 11px; background: #FEF2F2; border: 1px solid #FCA5A5; color: #B91C1C; }
.ajm-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 13px 22px; border-top: 1px solid rgba(226,232,240,.9); background: rgba(248,250,252,.8); }
.ajm-fbtn { display: inline-flex; align-items: center; gap: 6px; border-radius: 8px; font-size: 13px; font-weight: 600; padding: 9px 14px; cursor: pointer; font-family: inherit; border: 1px solid transparent; }
.ajm-fbtn:disabled { opacity: .5; cursor: not-allowed; }
.ajm-ghost { ${GLASS_BTN} color: #475569; }
.ajm-ghost:hover:not(:disabled) { background: rgba(255,255,255,.95); border-color: #CBD5E1; color: #1E293B; }
.ajm-danger { background: #fff; border-color: #FCA5A5; color: #B91C1C; }
.ajm-danger:hover:not(:disabled) { background: #FEF2F2; }
.ajm-primary { background: #2563EB; color: #fff; }
.ajm-primary:hover:not(:disabled) { background: #1E40AF; }
.ajm-spin { animation: ajm-rotate .8s linear infinite; }
@keyframes ajm-rotate { to { transform: rotate(360deg); } }
@media (max-width: 640px) { .ajm-overlay { padding: 0; align-items: flex-end; } .ajm-card { max-width: 100%; border-radius: 12px 12px 0 0; } }
`;

// Rendered once by the table so the per-row button/chip are styled.
export function AssignJobStyles() {
  return <style>{styles}</style>;
}

/* The Action cell: "Self-assign" when free, a green "You" chip when it's yours
 * (click to update/release), a grey lock chip with the owner's name otherwise.
 * The "You" chip only renders once `myEmail` is known (isAssignedToOther treats
 * an unknown user as "someone else"). */
export function AssignCell({ assignedTo, myEmail, onOpen, isAdmin = false, onRelease, onAssignToLead }) {
  // Admin "Assign to BL" (LinkedIn Feed rows while feed round-robin is off): the
  // caller passes onAssignToLead only when it applies.
  const toLead = isAdmin && onAssignToLead;
  if (!assignedTo) {
    const self = (
      <button type="button" className="ajm-btn" onClick={onOpen}>
        <UserPlus size={13} /> Self-assign
      </button>
    );
    if (!toLead) return self;
    return (
      <div className="ajm-stack">
        {self}
        <button type="button" className="ajm-btn lead" onClick={onAssignToLead}
          title="Assign this lead to one of your Business Leads">
          <Users size={13} /> Assign to BL
        </button>
      </div>
    );
  }
  const reassign = toLead ? (
    <button type="button" className="ajm-link" onClick={onAssignToLead}
      title="Give this lead to a different Business Lead">Reassign</button>
  ) : null;
  const withReassign = (chip) => (reassign ? <div className="ajm-stack">{chip}{reassign}</div> : chip);
  const tip = [
    `Assigned to ${assignedTo.name}`,
    assignedTo.assigned_at ? fmtTime(assignedTo.assigned_at) : "",
    assignedTo.note ? `“${assignedTo.note}”` : "",
  ].filter(Boolean).join("\n");
  if (!isAssignedToOther(assignedTo, myEmail)) {
    return withReassign(
      <button type="button" className="ajm-chip mine" title={`${tip}\nClick to update or unassign`} onClick={onOpen}>
        <span className="ajm-av" style={{ background: "#059669" }}>{initials(assignedTo.name)}</span>
        <span className="nm">You</span>
      </button>
    );
  }
  if (isAdmin && onRelease) {
    // Admin: someone else's job — click to unassign it (DELETE /jobs/{id}/assign allows admins).
    return withReassign(
      <button type="button" className="ajm-chip other admin" onClick={onRelease}
        title={`${tip}\nAdmin: you can open and work on this job. Click to unassign it.`}>
        <span className="ajm-av" style={{ background: "#64748B" }}>{initials(assignedTo.name)}</span>
        <span className="nm">{assignedTo.name}</span>
        <UserMinus size={12} style={{ flex: "none" }} />
      </button>
    );
  }
  return withReassign(
    <span className="ajm-chip other" title={isAdmin
      ? `${tip}\nAdmin access: you can open and work on this job.`
      : `${tip}\nOnly they can open or work on this job.`}>
      <span className="ajm-av" style={{ background: "#64748B" }}>{initials(assignedTo.name)}</span>
      <span className="nm">{assignedTo.name}</span>
      {!isAdmin && <Lock size={12} style={{ flex: "none" }} />}
    </span>
  );
}

/**
 * Modal for claiming a job ("Self-assign") or, when `assignedTo` is set (the
 * caller's own assignment), updating the comment or releasing it. Calls
 * POST /jobs/{id}/assign or DELETE /jobs/{id}/assign; a 409 (someone else
 * claimed it first) is shown inline. Escape / backdrop click close it unless busy.
 * @param {object} props
 * @param {{id: string, title: string, company: string}} props.job
 * @param {object|null} props.assignedTo Current assignment ({name, note, assigned_at}).
 * @param {(assignedTo: object|null) => void} props.onChange Gets the new assignment
 *   (null after unassign).
 * @param {() => void} props.onClose
 */
export default function AssignJobModal({ job, assignedTo, onChange = () => {}, onClose = () => {} }) {
  const mine = !!assignedTo;
  const [note, setNote] = useState(assignedTo?.note || "");
  const [busy, setBusy] = useState(""); // "" | "assign" | "unassign"
  const [error, setError] = useState("");

  useEffect(() => {
    /** Closes the modal on Escape unless a request is in flight. */
    const onKey = (e) => { if (e.key === "Escape" && !busy) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, busy]);

  /**
   * Assigns (with the trimmed note) or unassigns the job, reports the new assignment
   * via onChange and closes; on failure shows the error and keeps the modal open.
   * @param {"assign"|"unassign"} kind
   */
  const run = async (kind) => {
    setBusy(kind);
    setError("");
    try {
      const res = kind === "assign" ? await assignJob(job.id, note.trim()) : await unassignJob(job.id);
      onChange(res.assigned_to || null);
      onClose();
    } catch (err) {
      // A 409 means someone else claimed it first; its message names them.
      setError(err instanceof ApiError
        ? (err.status === 409 ? `${err.message} Refresh to see the latest.` : err.message)
        : "Something went wrong. Please try again.");
    } finally {
      setBusy("");
    }
  };

  return (
    <div className="ajm-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <style>{styles}</style>
      <div className="ajm-card" role="dialog" aria-modal="true" aria-label={mine ? "Your assignment" : "Self-assign"}>
        <div className="ajm-head">
          <span className="ajm-title">{mine ? "Assigned to you" : "Self-assign this job"}</span>
          <button className="ajm-close" onClick={onClose} disabled={!!busy} aria-label="Close"><X size={17} /></button>
        </div>

        <div className="ajm-body">
          <div className="ajm-job">
            <strong>{job.title}</strong>
            <span>{job.company}</span>
          </div>
          <div className="ajm-info">
            <Lock size={14} style={{ flex: "none", marginTop: 1 }} />
            {mine
              ? <span>Assigned {assignedTo.assigned_at ? fmtTime(assignedTo.assigned_at) : ""}. Only you can open this job or contact the POC until you unassign it.</span>
              : <span>Once assigned, only you can open this job or contact the POC. Others will see your name on it.</span>}
          </div>
          <span className="ajm-label">Comments <i>(optional)</i></span>
          <textarea className="ajm-textarea" value={note} onChange={(e) => setNote(e.target.value)} maxLength={1000}
            placeholder="e.g. Following up with the recruiter this week" />
          {error && <div className="ajm-err"><AlertCircle size={14} /> {error}</div>}
        </div>

        <div className="ajm-foot">
          <span>
            {mine && (
              <button className="ajm-fbtn ajm-danger" onClick={() => run("unassign")} disabled={!!busy}>
                {busy === "unassign" ? <RefreshCw size={14} className="ajm-spin" /> : <UserMinus size={14} />} Unassign
              </button>
            )}
          </span>
          <div style={{ display: "flex", gap: 8 }}>
            <button className="ajm-fbtn ajm-ghost" onClick={onClose} disabled={!!busy}>Cancel</button>
            <button className="ajm-fbtn ajm-primary" onClick={() => run("assign")} disabled={!!busy}>
              {busy === "assign" ? <RefreshCw size={14} className="ajm-spin" /> : <Check size={14} />}
              {mine ? "Save" : "Self-assign"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * Admin modal: give a LinkedIn Feed lead to one of the workspace's active Business
 * Leads (POST /jobs/{id}/assign-to), with an optional note. The list comes from
 * GET /phone-verifications/assignees (admins only), searched server-side. When the
 * lead already has an owner it is a reassignment.
 * @param {object} props
 * @param {{id: string, title: string, company: string}} props.job
 * @param {object|null} props.assignedTo Current assignment ({name, email, note}) or null.
 * @param {(assignedTo: object|null) => void} props.onChange Gets the new assignment.
 * @param {() => void} props.onClose
 */
export function AssignToLeadModal({ job, assignedTo, onChange = () => {}, onClose = () => {} }) {
  const [q, setQ] = useState("");
  const [leads, setLeads] = useState(null); // null = loading
  const [loadError, setLoadError] = useState("");
  const [picked, setPicked] = useState(assignedTo?.email || "");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    /** Closes the modal on Escape unless a request is in flight. */
    const onKey = (e) => { if (e.key === "Escape" && !busy) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, busy]);

  // Business Leads, re-fetched 250 ms after the search text settles.
  useEffect(() => {
    let cancelled = false;
    const t = setTimeout(() => {
      getPhoneLogAssignees(q.trim())
        .then((res) => { if (!cancelled) { setLeads(res?.items || []); setLoadError(""); } })
        .catch((err) => { if (!cancelled) { setLeads([]); setLoadError(err?.message || "Couldn't load Business Leads."); } });
    }, q ? 250 : 0);
    return () => { cancelled = true; clearTimeout(t); };
  }, [q]);

  const pickedLead = (leads || []).find((l) => (l.email || "").toLowerCase() === picked.toLowerCase());
  const pickedName = pickedLead?.name || (picked && assignedTo?.email?.toLowerCase() === picked.toLowerCase() ? assignedTo.name : "");

  /** Assigns the lead to the picked Business Lead, reports it via onChange and closes. */
  const submit = async () => {
    if (!picked) return;
    setBusy(true);
    setError("");
    try {
      const res = await assignJobToLead(job.id, picked, note.trim());
      onChange(res.assigned_to || null);
      onClose();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Something went wrong. Please try again.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="ajm-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <style>{styles}</style>
      <div className="ajm-card" role="dialog" aria-modal="true" aria-label="Assign to a Business Lead">
        <div className="ajm-head">
          <span className="ajm-title">{assignedTo ? "Reassign to a Business Lead" : "Assign to a Business Lead"}</span>
          <button className="ajm-close" onClick={onClose} disabled={busy} aria-label="Close"><X size={17} /></button>
        </div>

        <div className="ajm-body">
          <div className="ajm-job">
            <strong>{job.title}</strong>
            <span>{job.company} · LinkedIn Feed</span>
          </div>
          {assignedTo && (
            <div className="ajm-info">
              <Lock size={14} style={{ flex: "none", marginTop: 1 }} />
              <span>Currently assigned to {assignedTo.name}. Picking someone else moves it to them.</span>
            </div>
          )}
          <span className="ajm-label">Business Lead</span>
          <div className="ajm-search">
            <Search size={14} />
            <input id="ajm-lead-search" value={q} onChange={(e) => setQ(e.target.value)}
              placeholder="Search by name or email…" aria-label="Search Business Leads" />
          </div>
          <div className="ajm-leads" role="radiogroup" aria-label="Business Leads">
            {leads === null && <div className="ajm-empty">Loading Business Leads…</div>}
            {leads !== null && leads.length === 0 && (
              <div className="ajm-empty">{loadError || (q ? "No Business Lead matches that search." : "This workspace has no active Business Leads.")}</div>
            )}
            {(leads || []).map((l) => {
              const on = (l.email || "").toLowerCase() === picked.toLowerCase();
              return (
                <button key={l.id || l.email} type="button" role="radio" aria-checked={on}
                  className={"ajm-lead" + (on ? " on" : "")} onClick={() => setPicked(l.email)}>
                  <span className="ajm-radio" />
                  <span className="ajm-av" style={{ background: "#64748B" }}>{initials(l.name || l.email)}</span>
                  <span className="who">{l.name || l.email}<small>{l.email}</small></span>
                </button>
              );
            })}
          </div>
          <span className="ajm-label">Note <i>(optional, shown with the assignment)</i></span>
          <textarea id="ajm-lead-note" className="ajm-textarea" value={note} onChange={(e) => setNote(e.target.value)}
            maxLength={1000} placeholder="e.g. Large Java demand, call before Friday" />
          {error && <div className="ajm-err"><AlertCircle size={14} /> {error}</div>}
        </div>

        <div className="ajm-foot">
          <span />
          <div style={{ display: "flex", gap: 8 }}>
            <button className="ajm-fbtn ajm-ghost" onClick={onClose} disabled={busy}>Cancel</button>
            <button className="ajm-fbtn ajm-primary" onClick={submit} disabled={busy || !picked}>
              {busy ? <RefreshCw size={14} className="ajm-spin" /> : <Check size={14} />}
              {pickedName ? `Assign to ${pickedName}` : "Assign"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
