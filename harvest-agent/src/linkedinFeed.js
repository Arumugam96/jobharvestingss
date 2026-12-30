// Shared LinkedIn Feed (vendor-lead / post-search) run helpers, used by the
// Source Runs page (LinkedIn Feed tab) and the RFP Discovery page (LinkedIn source).
//
// A feed run is async: POST /run-linkedin-feed-agent answers 202 with a job_id,
// then GET /harvest-status/{job_id} is polled until the run leaves "running".

import { getHarvestStatus } from "./api";
import { makeStallWatch } from "./stallWatch";

/** Where a feed run reads LinkedIn posts — each can be run on its own. */
export const FEED_MODES = [
  { value: "both",   label: "Feed + Search" },
  { value: "feed",   label: "Home Feed only" },
  { value: "search", label: "Post Search only" },
];

/** Display label of a feed lead's opportunity type (scraped_jobs.job_type). */
export function feedLeadKind(jobType) {
  if (jobType === "urgent_direct_hiring") return "Urgent IT hiring";
  if (jobType === "direct_hiring") return "IT hiring";
  if (jobType === "vendor_registration") return "Vendor registration";
  return "Vendor requirement";
}

/**
 * Poll GET /harvest-status/{jobId} every `intervalMs` until the run leaves "running".
 * While running, calls onProgress(status, stalled) — `stalled` is true once the
 * message + saved count have been frozen past the stall threshold (e.g. the LLM is
 * down and each call waits out its timeout). On a terminal status (success,
 * no_results, stopped, failed, action_required) calls onDone(status) once; if a
 * poll request fails, calls onError(err) and stops.
 * @returns {Function} cancel — stops polling without calling any callback.
 */
export function pollHarvestJob(jobId, { onProgress, onDone, onError, intervalMs = 6000, stallWatch } = {}) {
  const watch = stallWatch || makeStallWatch();
  let timer = null;
  let cancelled = false;
  const tick = async () => {
    let st;
    try {
      st = await getHarvestStatus(jobId);
    } catch (err) {
      if (!cancelled && onError) onError(err);
      return;
    }
    if (cancelled) return;
    if (st.status === "running") {
      const { stalled } = watch.note(`${st.message || ""}|${st.combined ?? 0}`);
      if (onProgress) onProgress(st, stalled);
      timer = setTimeout(tick, intervalMs);
      return;
    }
    if (onDone) onDone(st);
  };
  tick();
  return () => {
    cancelled = true;
    clearTimeout(timer);
  };
}
