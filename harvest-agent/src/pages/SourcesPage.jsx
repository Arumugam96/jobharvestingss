import { useCallback, useEffect, useRef, useState } from "react";
import { Eye, Loader2, Play, AlertTriangle } from "lucide-react";
import StopHarvestButton from "../components/StopHarvestModal";
import { makeStallWatch, STALL_WARN_MS, STALL_WARN_MSG } from "../stallWatch";
import {
  getHarvestStatus, getActiveRun, ApiError,
  runLinkedinAgent, getLinkedinResults, getLinkedinResult,
  runNaukriAgent, getNaukriResults, getNaukriResult,
  runDiceAgent, getDiceResults, getDiceResult,
  runLinkedinFeedAgent, getLinkedinFeedResults, getLinkedinFeedResult,
} from "../api";
import { C } from "../theme";
import { StatusPill, PlainHeader, fmtDate } from "../components/ui";
import LogCallShield from "../components/LogCallShield";

/* ── Source Runs page (single-source trigger + results, per source) ─────── */
const SOURCE_TABS = [
  { key: "linkedin", label: "LinkedIn", run: runLinkedinAgent, list: getLinkedinResults, one: getLinkedinResult },
  { key: "naukri",   label: "Naukri",   run: runNaukriAgent,   list: getNaukriResults,   one: getNaukriResult },
  { key: "dice",     label: "Dice",     run: runDiceAgent,     list: getDiceResults,     one: getDiceResult },
  // LinkedIn Home Feed leads — async run (202 + poll), unlike the synchronous
  // job-board runs above; `async: true` switches SourceRunsPage to the poll flow.
  { key: "feed",     label: "LinkedIn Feed", run: runLinkedinFeedAgent, list: getLinkedinFeedResults, one: getLinkedinFeedResult, async: true },
];

// Where the LinkedIn Feed (vendor-lead) run reads posts — each can be run on its own.
const FEED_MODES = [
  { value: "both",   label: "Feed + Search" },
  { value: "feed",   label: "Home Feed only" },
  { value: "search", label: "Post Search only" },
];

/**
 * Source Runs page: tabs per source (LinkedIn, Naukri, Dice, LinkedIn Feed) to trigger a
 * single-source harvest and browse that source's saved runs and their jobs.
 * Job-board runs await one long synchronous request (with a one-shot stall notice); if that
 * request is cut off (proxy 502/504 or a dropped connection) the run may still be going, so the
 * controls stay locked while GET /active-run reports a run. The Feed run is async (202) and is
 * polled via GET /harvest-status with a stall watchdog.
 * @param {object} props
 * @param {boolean} props.harvestRunning - app-wide single-flight flag; locks the Run button.
 * @param {Function} props.setHarvestRunning - setter for that flag.
 */
export default function SourceRunsPage({ harvestRunning, setHarvestRunning }) {
  const [tab, setTab] = useState("linkedin");
  const [results, setResults] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [running, setRunning] = useState(false);
  const [runMessage, setRunMessage] = useState("");
  const [stallWarn, setStallWarn] = useState(""); // amber "no progress" notice while a run is stalled
  const [viewing, setViewing] = useState(null); // { runId, jobs } | null
  const [feedMode, setFeedMode] = useState("both"); // LinkedIn Feed tab: where to read posts
  const pollTimer = useRef(null); // async feed run: recursive setTimeout handle
  const stallWatch = useRef(makeStallWatch());
  const syncStallTimer = useRef(null); // synchronous single-source run: one-shot stall notice
  const activeRunTimer = useRef(null); // dropped synchronous run: GET /active-run watch

  const current = SOURCE_TABS.find((t) => t.key === tab);
  const currentRef = useRef(current); // latest tab, for the active-run watch's results reload
  currentRef.current = current;

  const fetchResults = useCallback(async (t) => {
    setLoading(true);
    setError("");
    try {
      const res = await t.list();
      setResults(res.results || []);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not reach the harvest backend.");
      setResults([]);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { clearTimeout(pollTimer.current); clearTimeout(syncStallTimer.current); setStallWarn(""); setViewing(null); fetchResults(current); }, [tab]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => () => { clearTimeout(pollTimer.current); clearTimeout(syncStallTimer.current); clearTimeout(activeRunTimer.current); }, []); // clear timers on unmount

  /** After a synchronous run request was cut off, poll GET /active-run every 15s and keep the
   * Run controls locked while the backend reports a run in progress; once it reports none,
   * unlock and reload the shown tab's results. Errors (backend still unreachable) just retry. */
  const watchActiveRun = (runTab) => {
    clearTimeout(activeRunTimer.current);
    /** One /active-run check: reschedule while active (or on error), otherwise release the lock. */
    const tick = async () => {
      try {
        const res = await getActiveRun();
        if (!res?.active) {
          setRunMessage(`The ${runTab.label} harvest is no longer running — check its saved runs below for the outcome.`);
          setRunning(false);
          setHarvestRunning(false);
          fetchResults(currentRef.current);
          return;
        }
      } catch { /* backend unreachable — keep the lock and retry */ }
      activeRunTimer.current = setTimeout(tick, 15000);
    };
    tick();
  };

  // Poll a background feed run to completion (reuses GET /harvest-status; the run
  // carries a job_id). action_required = LinkedIn session not authenticated.
  const pollFeed = (jobId, feedTab) => {
    /** One status poll: reschedule every 6s while running, otherwise report the outcome,
     * reload results on success and release the run lock. */
    const tick = async () => {
      try {
        const st = await getHarvestStatus(jobId);
        if (st.status === "running") {
          setRunMessage(st.message || "Harvesting LinkedIn — collecting & classifying posts…");
          // Watchdog: warn (without failing) if message + count freeze for 2 min —
          // e.g. the extraction LLM is down and each call is waiting out its timeout.
          const { stalled } = stallWatch.current.note(`${st.message || ""}|${st.combined ?? 0}`);
          setStallWarn(stalled ? STALL_WARN_MSG : "");
          pollTimer.current = setTimeout(tick, 6000);
          return;
        }
        setStallWarn("");
        if (st.status === "action_required") {
          setRunMessage(st.error || st.message || "LinkedIn session not authenticated — connect LinkedIn (Rule Engine) and retry.");
        } else if (st.status === "failed") {
          setRunMessage(`Failed: ${st.error || st.message}`);
        } else {
          setRunMessage(`${st.status === "success" ? "Success" : "No results"} — ${st.combined ?? 0} vendor leads extracted (run_id: ${st.run_id}).`);
          fetchResults(feedTab);
        }
      } catch (err) {
        setRunMessage(err instanceof ApiError ? `Failed: ${err.message}` : "Lost contact with the backend while polling.");
      }
      setStallWarn("");
      setRunning(false);
      setHarvestRunning(false);
    };
    tick();
  };

  /** Start a harvest for the current tab (refused while another harvest runs); async runs
   * hand off to pollFeed, sync runs report the result and reload the list. A 409 keeps the
   * controls locked; a sync request cut off by a 502/504 or a dropped connection reports that
   * the run may still be going and hands off to watchActiveRun instead of claiming failure. */
  const handleRun = async () => {
    if (harvestRunning) {
      setRunMessage("Another harvest is already running (Rule Engine or another source tab) — wait for it to finish. Running two at once collides on the shared browser profile and both fail.");
      return;
    }
    const isAsync = current.async;
    const feedTab = current;
    setRunning(true);
    setHarvestRunning(true);
    setStallWarn("");
    stallWatch.current.reset();
    setRunMessage(isAsync
      ? `Starting ${current.label} harvest…`
      : `Running ${current.label} harvest — this calls a synchronous endpoint and can take several minutes. Don't close this tab.`);
    // Synchronous single-source run: the UI awaits one long request, so there's
    // no poll to hang a watchdog on. Arm a one-shot notice that fires if the
    // request runs past the stall threshold, so a hung backend (e.g. LLM down,
    // waiting out its timeout) doesn't just look like a frozen "don't close" line.
    if (!isAsync) {
      clearTimeout(syncStallTimer.current);
      syncStallTimer.current = setTimeout(
        () => setStallWarn("Still running — the LLM server may be slow or down; you can keep waiting or check the server."),
        STALL_WARN_MS,
      );
    }
    try {
      const res = await (current.key === "feed" ? current.run(feedMode) : current.run());
      if (res.status === "failed") {
        setRunMessage(`Failed: ${res.reason || res.message}`);
        clearTimeout(syncStallTimer.current);
        setStallWarn("");
        setRunning(false);
        setHarvestRunning(false);
        return;
      }
      if (isAsync) {
        // 202 accepted — keep controls frozen and poll the background run to done.
        const modeLabel = (FEED_MODES.find((m) => m.value === res.mode) || {}).label || "LinkedIn";
        setRunMessage(`Vendor-lead harvest started — ${modeLabel} (run_id: ${res.run_id}) — collecting & classifying posts…`);
        pollFeed(res.job_id, feedTab);
        return;
      }
      setRunMessage(`${res.status === "success" ? "Success" : "No results"} — ${res.total_found ?? 0} jobs found (run_id: ${res.run_id}).`);
      fetchResults(current);
      setRunning(false);
      setHarvestRunning(false);
    } catch (err) {
      // The synchronous request outlived the proxy (nginx 502/504) or the connection
      // dropped — the harvest itself is likely still running server-side. Keep the
      // controls locked until GET /active-run says it's done.
      const dropped = !(err instanceof ApiError) || err.status === 502 || err.status === 504;
      if (!isAsync && dropped) {
        setRunMessage(`Lost the connection while the ${current.label} harvest was running — it may still be running on the server. Run stays disabled until the backend reports it has finished.`);
        watchActiveRun(current);
        return;
      }
      // 409 = a harvest is already running — keep controls frozen.
      const conflict = err instanceof ApiError && err.status === 409;
      setRunMessage(err instanceof ApiError ? `Failed: ${err.message}` : "Could not reach the harvest backend.");
      setRunning(false);
      setHarvestRunning(conflict);
    } finally {
      clearTimeout(syncStallTimer.current);
      setStallWarn("");
    }
  };

  /** Load one saved run's jobs for the current source into the inline viewer. */
  const handleView = async (runId) => {
    setViewing({ runId, jobs: null, loading: true });
    try {
      const res = await current.one(runId);
      setViewing({ runId, jobs: res.jobs || [], loading: false });
    } catch (err) {
      setViewing({ runId, jobs: [], loading: false, error: err instanceof ApiError ? err.message : "Could not load this run." });
    }
  };

  return (
    <main className="ha-main">
      <div className="ha-pagehead">
        <div className="ha-pagehead-titles">
          <h1>Source Runs</h1>
          <p className="ha-sub">
            Trigger a single-source harvest and browse its saved results. "LinkedIn Feed" finds companies
            looking for staffing / recruitment vendors (vendor registration, C2C / contract requirements) in the
            Home Feed and LinkedIn post search.
          </p>
        </div>
        <div className="ha-pagehead-actions">
          {current.key === "feed" && (
            <select className="ha-btn" value={feedMode} onChange={(e) => setFeedMode(e.target.value)}
              disabled={running || harvestRunning} title="Where the vendor-lead run reads LinkedIn posts"
              style={{ background: "#fff", border: "1px solid rgba(148,163,184,.5)", color: C.text }}>
              {FEED_MODES.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
            </select>
          )}
          <StopHarvestButton harvestRunning={harvestRunning}
            onStopped={() => setRunMessage("Stop requested — the run will halt shortly and save its jobs. The report email is deferred to the next successful run.")} />
          <button className="ha-btn ha-btn-primary" onClick={handleRun} disabled={running || harvestRunning}
            style={harvestRunning && !running ? { background: "#94A3B8", borderColor: "#94A3B8" } : undefined}
            title={harvestRunning && !running ? "A harvest is already running — controls locked until it finishes" : undefined}>
            {(running || harvestRunning) ? <Loader2 size={16} className="ha-spin" /> : <Play size={16} />}
            {running ? "Running…" : harvestRunning ? "Running elsewhere…" : `Run ${current.label} Only`}
          </button>
        </div>
      </div>

      <div className="ha-pagebody">
        <div style={{ display: "flex", gap: 8 }}>
          {SOURCE_TABS.map((t) => (
            <button key={t.key} className="ha-btn" style={{
              background: tab === t.key ? C.primary : "rgba(255,255,255,.75)",
              color: tab === t.key ? "#fff" : C.textSoft,
              border: "1px solid " + (tab === t.key ? C.primary : "rgba(148,163,184,.5)"),
            }} onClick={() => setTab(t.key)}>{t.label}</button>
          ))}
        </div>

        {runMessage && <div className="ha-card" style={{ padding: "12px 16px", fontSize: 13.5, color: C.text }}>{runMessage}</div>}
        {stallWarn && (
          <div className="ha-card" style={{ padding: "12px 16px", fontSize: 13.5, color: "#B45309", display: "flex", alignItems: "center", gap: 8 }}>
            <AlertTriangle size={16} /> {stallWarn}
          </div>
        )}
        {error && <div className="ha-errbanner">{error}</div>}

        {viewing ? (
          <div className="ha-card" style={{ overflow: "hidden" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", padding: "14px 16px", borderBottom: "1px solid #EEF2F7" }}>
              <b>{viewing.runId}</b>
              <button className="ha-btn ha-btn-secondary" onClick={() => setViewing(null)}>Back to results</button>
            </div>
            {viewing.loading && <div style={{ padding: 24, textAlign: "center", color: "#94A3B8" }}>Loading…</div>}
            {viewing.error && <div className="ha-errbanner" style={{ margin: 16 }}>{viewing.error}</div>}
            {!viewing.loading && !viewing.error && current.key === "feed" && (
              <div className="ha-table-scroll">
                <table className="ha-table" style={{ minWidth: 1200 }}>
                  <thead className="ha-thead"><tr>
                    <PlainHeader label="Opportunity" width={300} /><PlainHeader label="Company" width={200} />
                    <PlainHeader label="Engagement" width={140} /><PlainHeader label="Location" width={170} />
                    <PlainHeader label="Posted by" width={180} /><PlainHeader label="Contact" width={200} />
                    <PlainHeader label="Posted" width={110} /><PlainHeader label="Post" align="center" width={70} />
                  </tr></thead>
                  <tbody>
                    {viewing.jobs.map((j, i) => (
                      <tr key={i} className="ha-row">
                        <td className="ha-td">
                          <div style={{ fontWeight: 600 }}>{j.job_title}</div>
                          <div style={{ fontSize: 12, color: C.textSoft }}>
                            {j.job_type === "urgent_direct_hiring" ? "Urgent IT hiring"
                              : j.job_type === "vendor_registration" ? "Vendor registration" : "Vendor requirement"}
                            {j.hiring_entity && j.hiring_entity !== "Ambiguous" ? ` · ${j.hiring_entity}` : ""}
                          </div>
                        </td>
                        <td className="ha-td">{j.company}</td>
                        <td className="ha-td">{j.employment_type}</td>
                        <td className="ha-td">{j.location}</td>
                        <td className="ha-td">{j.job_poster_name}</td>
                        <td className="ha-td" style={{ fontSize: 12.5 }}>
                          {[j.email_id, j.contact_number].filter(Boolean).join(" · ") || "—"}
                          {j.contact_number && (
                            <LogCallShield jobId={j.id} phone={j.contact_number} phoneSource="job"
                              pocName={j.job_poster_name || ""} company={j.company || ""} email={j.email_id || ""} />
                          )}
                        </td>
                        <td className="ha-td">{j.posted_date}</td>
                        <td className="ha-td" style={{ textAlign: "center" }}>
                          {j.job_url ? <a href={j.job_url} target="_blank" rel="noopener noreferrer">Open</a> : "—"}
                        </td>
                      </tr>
                    ))}
                    {viewing.jobs.length === 0 && (
                      <tr><td className="ha-td" colSpan={8} style={{ textAlign: "center", padding: 24, color: "#94A3B8" }}>No vendor leads in this run.</td></tr>
                    )}
                  </tbody>
                </table>
              </div>
            )}
            {!viewing.loading && !viewing.error && current.key !== "feed" && (
              <div className="ha-table-scroll">
                <table className="ha-table" style={{ minWidth: 900 }}>
                  <thead className="ha-thead"><tr>
                    <PlainHeader label="Job title" width={320} /><PlainHeader label="Company" width={220} />
                    <PlainHeader label="Location" width={210} /><PlainHeader label="Posted" width={150} />
                  </tr></thead>
                  <tbody>
                    {viewing.jobs.map((j, i) => (
                      <tr key={i} className="ha-row">
                        <td className="ha-td">{j.job_title}</td>
                        <td className="ha-td">{j.company}</td>
                        <td className="ha-td">{j.location}</td>
                        <td className="ha-td">{j.posted_date}</td>
                      </tr>
                    ))}
                    {viewing.jobs.length === 0 && (
                      <tr><td className="ha-td" colSpan={4} style={{ textAlign: "center", padding: 24, color: "#94A3B8" }}>No jobs in this run.</td></tr>
                    )}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        ) : (
          <div className="ha-card" style={{ overflow: "hidden" }}>
            <div className="ha-table-scroll">
              <table className="ha-table" style={{ minWidth: 1080 }}>
                <thead className="ha-thead"><tr>
                  <PlainHeader label="Run ID" width={190} /><PlainHeader label="Status" width={120} /><PlainHeader label="Executed" width={160} />
                  <PlainHeader label="Total found" width={110} /><PlainHeader label={current.key === "feed" ? "Mode" : "Keyword"} width={150} /><PlainHeader label="Location" width={150} />
                  <PlainHeader label="Action" align="center" width={90} />
                </tr></thead>
                <tbody>
                  {loading && <tr><td className="ha-td" colSpan={7} style={{ textAlign: "center", padding: 24, color: "#94A3B8" }}>Loading…</td></tr>}
                  {!loading && results.map((r) => (
                    <tr key={r.run_id} className="ha-row">
                      <td className="ha-td">{r.run_id}</td>
                      <td className="ha-td"><StatusPill status={r.status} /></td>
                      <td className="ha-td" style={{ color: C.textSoft }}>{fmtDate(r.executed_at)}</td>
                      <td className="ha-td" style={{ fontWeight: 600 }}>{r.total_found}</td>
                      <td className="ha-td">{r.keyword}</td>
                      <td className="ha-td">{r.location}</td>
                      <td className="ha-td"><div style={{ display: "flex", justifyContent: "center" }}>
                        <button className="ha-act" title="View" onClick={() => handleView(r.run_id)}><Eye size={16} /></button>
                      </div></td>
                    </tr>
                  ))}
                  {!loading && !error && results.length === 0 && (
                    <tr><td className="ha-td" colSpan={7} style={{ textAlign: "center", padding: 24, color: "#94A3B8" }}>
                      No {current.label} runs yet — click "Run {current.label} Only" above.
                    </td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </main>
  );
}
