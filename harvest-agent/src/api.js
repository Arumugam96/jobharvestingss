import { getDevTenant } from "./devTenant";

// `??` (not `||`) so an explicit empty string — same-origin deployment behind
// nginx, see harvest-agent/Dockerfile — isn't overridden by the dev default.
const API_BASE = process.env.REACT_APP_API_BASE_URL ?? "http://localhost:8000";

class ApiError extends Error {
  /**
   * @param {string} message human-readable error (from the response body when present)
   * @param {number} status HTTP status code
   * @param {*} body parsed JSON response body, or null
   */
  constructor(message, status, body) {
    super(message);
    this.status = status;
    this.body = body;
  }
}

/**
 * Whether an error from request() looks transient — worth retrying rather than
 * treating as a real outcome: a network failure (fetch rejected, so not an
 * ApiError), a request timeout (408), rate limiting (429) or any 5xx, including
 * the 502/504 nginx returns when it gives up on a slow upstream.
 * @param {*} err the caught error
 * @returns {boolean}
 */
export function isTransientError(err) {
  if (!(err instanceof ApiError)) return true;
  return err.status === 408 || err.status === 429 || err.status >= 500;
}

/**
 * fetch() wrapper used by every API call: prefixes API_BASE, sends the session
 * cookie and the X-Dev-Tenant header, and parses the JSON body.
 * A caller's `options.headers` are merged over the defaults (Content-Type,
 * X-Dev-Tenant) rather than replacing them.
 * A 401 outside /auth/* also dispatches the window "auth:logout" event.
 * @param {string} path API path (appended to API_BASE)
 * @param {RequestInit} [options] fetch options; `headers` are merged, not replaced
 * @returns {Promise<*>} the parsed JSON body (null when the response had none)
 * @throws {ApiError} on any non-2xx response
 */
async function request(path, options = {}) {
  const { headers, ...rest } = options;
  const res = await fetch(`${API_BASE}${path}`, {
    // Send the HttpOnly session cookie on every call — this is how the browser
    // authenticates now (no bearer token is stored in JS). Required for the
    // cross-origin dev setup (localhost:3000 → :8000) to include credentials.
    credentials: "include",
    ...rest,
    // Merged last so a caller passing options.headers can't wipe the defaults.
    headers: {
      "Content-Type": "application/json",
      // Which tenant to impersonate under the backend's auth bypass (see
      // devTenant.js). Sent unconditionally — even from production builds —
      // because the backend only reads it when it runs with AUTH_ENABLED=false;
      // with auth on it's ignored, so it's inert in a normal deployment.
      "X-Dev-Tenant": getDevTenant(),
      ...(headers || {}),
    },
  });
  let body = null;
  try {
    body = await res.json();
  } catch {
    // no JSON body
  }
  if (!res.ok) {
    // A 401 on any non-auth endpoint means the session expired or was revoked.
    // Signal App.js to fall back to login; the /auth/* calls handle their own
    // 401s (wrong OTP / unauthenticated /auth/me on startup) inline.
    if (res.status === 401 && !path.startsWith("/auth/")) {
      window.dispatchEvent(new Event("auth:logout"));
    }
    // FastAPI uses {detail}; our HarvestException handler nests it under
    // {error: {message}} (e.g. the 409 "a harvest is already running").
    const message =
      (body && (body.detail || body.message || (body.error && body.error.message))) ||
      `Request to ${path} failed with status ${res.status}`;
    throw new ApiError(typeof message === "string" ? message : JSON.stringify(message), res.status, body);
  }
  return body;
}

/*
 * Full client covering every endpoint in the FastAPI Integration Guide (api.txt),
 * plus GET /jobs (real, live, not in the doc, but the only endpoint that returns
 * individual job records — needed for the Harvested Jobs table).
 */

function qs(params) {
  const usp = new URLSearchParams();
  Object.entries(params || {}).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== "") usp.set(k, v);
  });
  const s = usp.toString();
  return s ? `?${s}` : "";
}

// ── Auth (OTP email login) ─────────────────────────────────────────────────────

/** POST /auth/request-otp — email a login OTP. 429 (with Retry-After) if on cooldown; 422 if not an @sightspectrum.com address. */
export function requestOtp(email) {
  return request("/auth/request-otp", { method: "POST", body: JSON.stringify({ email }) });
}

/** POST /auth/verify-otp — exchange the OTP for a JWT; returns {access_token, token_type}. Generic 401 on wrong/expired/consumed/too-many.
 * `workspace` ("internal"|"us"|"in") is the login page's switch — FOR NOW it decides
 * the user's tenant (any allowed user may enter any workspace); omitted → domain fallback. */
export function verifyOtp(email, otp, workspace) {
  return request("/auth/verify-otp", { method: "POST", body: JSON.stringify({ email, otp, workspace }) });
}

/** GET /auth/me — the current authenticated user; used to validate the session cookie on load. */
export function getMe() {
  return request("/auth/me");
}

/** POST /auth/logout — revoke the current session and clear its cookie. */
export function logout() {
  return request("/auth/logout", { method: "POST" });
}

/** GET /auth/users — users and their roles (admins only). Returns { items: [{id, email, tenant_id, role, role_label, is_active, created_at}] }. */
export function listUsers() {
  return request("/auth/users");
}

/** GET /auth/roles — every assignable role (admins only).
 * Returns { items: [{id, name, label, description}] }; `name` is the key sent to setUserRole. */
export function getRoles() {
  return request("/auth/roles");
}

/** PATCH /auth/users/{id}/role — set a user's role to any GET /auth/roles `name`
 * ("user" | "admin" | "business_lead"; admins only). Returns the updated user (same shape
 * as a listUsers item). 400 for your own role, 404 unknown user, 422 unknown role. */
export function setUserRole(userId, role) {
  return request(`/auth/users/${encodeURIComponent(userId)}/role`, {
    method: "PATCH",
    body: JSON.stringify({ role }),
  });
}

// ── Jobs ─────────────────────────────────────────────────────────────────────

/** GET /jobs — paginated, filterable, sortable list of harvested jobs. */
export function getJobs(params = {}) {
  return request(`/jobs${qs(params)}`);
}

/** GET /jobs/facets — distinct Company/Job/POC dropdown values + whole-dataset
 * stat counts. The jobs page is paginated server-side, so filter options and
 * header stats come from here instead of the loaded rows. `{source: "Demand"}`
 * returns the facets of Demand Search jobs only. */
export function getJobsFacets(params = {}) {
  return request(`/jobs/facets${qs(params)}`);
}

/** GET /jobs/{id} — one job record by id (deep links / refresh on the detail page). */
export function getJob(id) {
  return request(`/jobs/${encodeURIComponent(id)}`);
}

/** PATCH /jobs/{id} — edit hiring_entity / company / company_size / domain /
 * job_poster_name / job_poster_designation (only the keys sent change; admins and
 * business leads). `apply_to_company: true` also copies the hiring_entity /
 * company_size / domain sent to every job of the same company and saves them as the
 * company's manual override for future harvests. Returns
 * { job: <GET /jobs/{id} shape>, updated_other_jobs, company_override }; 403 not
 * allowed, 422 bad value. */
export function updateJob(jobId, body) {
  return request(`/jobs/${encodeURIComponent(jobId)}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

/** POST /jobs/manual — add a job by hand (My Workspace "Add job"; admins and
 * business leads). Only job_title + company are required; the job gets source
 * "Manual" and is assigned to the caller. Returns { job: <GET /jobs/{id} shape> };
 * 409 { detail: { message, existing_job_id } } when the job link already exists,
 * 422 bad value, 403 not allowed. */
export function createManualJob(body) {
  return request("/jobs/manual", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

// ── Company classification (admins only — 403 otherwise) ─────────────────────

/** GET /company-overrides — the tenant's company classification overrides, newest
 * first. params: { q, source ("manual"|"llm"), page, page_size }. Returns
 * { items: [{id, company_key, company_name, hiring_entity, company_size, domain,
 * source, updated_by_email, created_at, updated_at}], total, page, page_size }. */
export function listCompanyOverrides(params = {}) {
  return request(`/company-overrides${qs(params)}`);
}

/** PUT /company-overrides/{key} — create / replace a manual override (`key` = an
 * existing company_key or a company name). body: { company_name?, hiring_entity,
 * company_size, domain } — null/"" clears a field. Returns the override. 422 bad value. */
export function saveCompanyOverride(companyKey, body) {
  return request(`/company-overrides/${encodeURIComponent(companyKey)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** DELETE /company-overrides/{key} — remove an override (404 when none). */
export function deleteCompanyOverride(companyKey) {
  return request(`/company-overrides/${encodeURIComponent(companyKey)}`, { method: "DELETE" });
}

/** GET /classification-keywords — the tenant's added terms:
 * { lists: { staffing: [{id, list, term, created_by_email, created_at}], direct: [...], gcc: [...] } }. */
export function listClassificationKeywords() {
  return request("/classification-keywords");
}

/** POST /classification-keywords — add `term` to list "staffing" | "direct" | "gcc".
 * Returns the keyword plus `created` (false when it already existed). 422 bad list/term. */
export function addClassificationKeyword(list, term) {
  return request("/classification-keywords", {
    method: "POST",
    body: JSON.stringify({ list, term }),
  });
}

/** DELETE /classification-keywords/{id} — remove a term (404 when none). */
export function deleteClassificationKeyword(id) {
  return request(`/classification-keywords/${encodeURIComponent(id)}`, { method: "DELETE" });
}

/** GET /jobs/{id}/outreach-detail — the job detail page's Resdex candidates (latest
 * search: status, Boolean query, filters, candidate profiles) plus every outreach
 * email sent for the job (initial + follow-ups, with delivery status and which
 * candidates each included). Returns { job_id, job_url, resdex: {...}|null, emails: [...] }. */
export function getJobOutreachDetail(jobId) {
  return request(`/jobs/${encodeURIComponent(jobId)}/outreach-detail`);
}

/** POST /jobs/{id}/resdex-search — search Naukri Resdex now for a job whose harvest
 * saved the queries without searching (recruiter logged out, session expired, cap,
 * error). Runs the saved T1–T3 queries in the background (202 {job_id, status:
 * "running"}); poll getJobOutreachDetail until `resdex_running` is false. A failed
 * check is a 409 with detail {code, message} — code: recruiter_logged_out |
 * session_busy | harvest_running | already_searched | no_saved_queries | demand_job |
 * resdex_disabled. No email is sent. */
export function runJobResdexSearch(jobId) {
  return request(`/jobs/${encodeURIComponent(jobId)}/resdex-search`, { method: "POST" });
}

/** POST /jobs/{id}/assign — "Assign to me", with an optional note. Returns
 * { job_id, assigned_to: {email, name, assigned_at, note} }; 409 when someone
 * else already holds the job. Once assigned, only the assignee can open the job
 * or run outreach on it. */
export function assignJob(jobId, note = "") {
  return request(`/jobs/${encodeURIComponent(jobId)}/assign`, {
    method: "POST",
    body: JSON.stringify({ note }),
  });
}

/** POST /jobs/{id}/reject — admin: reject a LinkedIn Feed lead after review. The
 * lead is kept but hidden from Harvested Jobs (GET /jobs?review=rejected lists it).
 * Returns { job_id, rejected: {email, name, rejected_at} }; 422 for any other source. */
export function rejectFeedLead(jobId) {
  return request(`/jobs/${encodeURIComponent(jobId)}/reject`, { method: "POST" });
}

/** POST /jobs/{id}/restore — admin: undo a rejection. Returns { job_id, rejected: null }. */
export function restoreFeedLead(jobId) {
  return request(`/jobs/${encodeURIComponent(jobId)}/restore`, { method: "POST" });
}

/** POST /jobs/{id}/assign-to — admin: give a LinkedIn Feed lead to a Business Lead
 * (`email`), with an optional note; may reassign a held lead. Returns
 * { job_id, assigned_to }. 409 while feed round-robin is on; 422 when the job isn't
 * a feed lead or `email` isn't an active Business Lead of its workspace. */
export function assignJobToLead(jobId, email, note = "") {
  return request(`/jobs/${encodeURIComponent(jobId)}/assign-to`, {
    method: "POST",
    body: JSON.stringify({ email, note }),
  });
}

/** GET /jobs/{id}/comments — the job's comments, newest first:
 * { job_id, comments: [{id, body, author_name, author_email, created_at, updated_at, edited, can_edit}],
 *   assignment_note }. 403 if the job is locked to someone else (admins pass). */
export function getJobComments(jobId) {
  return request(`/jobs/${encodeURIComponent(jobId)}/comments`);
}

/** POST /jobs/{id}/comments — add a comment; returns the new comment. */
export function addJobComment(jobId, body) {
  return request(`/jobs/${encodeURIComponent(jobId)}/comments`, {
    method: "POST",
    body: JSON.stringify({ body }),
  });
}

/** PATCH /jobs/{id}/comments/{commentId} — edit a comment (author or admin). */
export function updateJobComment(jobId, commentId, body) {
  return request(`/jobs/${encodeURIComponent(jobId)}/comments/${encodeURIComponent(commentId)}`, {
    method: "PATCH",
    body: JSON.stringify({ body }),
  });
}

/** DELETE /jobs/{id}/comments/{commentId} — delete a comment (author or admin). */
export function deleteJobComment(jobId, commentId) {
  return request(`/jobs/${encodeURIComponent(jobId)}/comments/${encodeURIComponent(commentId)}`, {
    method: "DELETE",
  });
}

/** GET /jobs/comments/latest?job_ids=… — { items: { job_id: { latest: comment, count } } }
 * for the visible rows; jobs without comments (or locked to someone else) are absent. */
export function getLatestJobComments(jobIds = []) {
  const ids = jobIds.slice(0, 200).join(",");
  return request(`/jobs/comments/latest?job_ids=${encodeURIComponent(ids)}`);
}

/** POST /jobs/{id}/convert-lead — convert a My Workspace job into an active lead.
 * `dueDate` is "YYYY-MM-DD" (today or later). 409 when already converted. Returns the lead. */
export function convertJobToLead(jobId, { demandCount, dueDate }) {
  return request(`/jobs/${encodeURIComponent(jobId)}/convert-lead`, {
    method: "POST",
    body: JSON.stringify({ demand_count: demandCount, due_date: dueDate }),
  });
}

/** GET /jobs/leads/active — my active leads (admins: every lead), soonest due first. Returns { items }. */
export function getActiveLeads() {
  return request("/jobs/leads/active");
}

/** DELETE /jobs/leads/{leadId} — move an active lead back to My Workspace (the user who
 * converted it, or an admin). Returns { id, job_id }. */
export function revertActiveLead(leadId) {
  return request(`/jobs/leads/${encodeURIComponent(leadId)}`, { method: "DELETE" });
}

/** POST /jobs/leads/{leadId}/hold — put an active lead on hold; `comment` (why) is required.
 * Returns the updated lead. */
export function holdActiveLead(leadId, comment) {
  return request(`/jobs/leads/${encodeURIComponent(leadId)}/hold`, {
    method: "POST",
    body: JSON.stringify({ comment }),
  });
}

/** POST /jobs/leads/{leadId}/activate — make an on-hold lead active again. Returns the updated lead. */
export function activateActiveLead(leadId) {
  return request(`/jobs/leads/${encodeURIComponent(leadId)}/activate`, { method: "POST" });
}

/** GET /reminders/items — my reminders (admins: every reminder), by date then time. Returns { items }. */
export function getReminders() {
  return request("/reminders/items");
}

/** POST /reminders/items — create a reminder { type, company, title, date, time, poc, role, note }.
 * Returns the reminder. */
export function createReminder(body) {
  return request("/reminders/items", { method: "POST", body: JSON.stringify(body) });
}

/** PATCH /reminders/items/{id} — { status: "pending"|"done" } and/or { date } (snooze). Returns the reminder. */
export function updateReminder(id, changes) {
  return request(`/reminders/items/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify(changes),
  });
}

/** DELETE /jobs/{id}/assign — release a job you assigned to yourself (403 for anyone else). */
export function unassignJob(jobId) {
  return request(`/jobs/${encodeURIComponent(jobId)}/assign`, { method: "DELETE" });
}

/** GET /jobs/assignment-reminders/summary — how many of my self-assigned jobs are still
 * mine `days` (default 7) after I claimed them, reminder not yet dismissed.
 * Returns { due, days, oldest_assigned_at }. */
export function getAssignmentReminders() {
  return request("/jobs/assignment-reminders/summary");
}

/** POST /jobs/assignment-reminders/dismiss — dismiss every due self-assignment reminder. Returns { updated }. */
export function dismissAssignmentReminders() {
  return request("/jobs/assignment-reminders/dismiss", { method: "POST" });
}

// ── Phone call verification ────────────────────────────────────────────────────
// A "call view" is { id, job_id, phone, phone_source, contact_name,
// status: "answered"|"unanswered", outcome, details, proof: [{name, size, type, src}],
// remarks, follow_up, follow_up_due_at (the reminder time), follow_up_done_at,
// called_by: {email, name}, called_at } — plus `attempts` (calls on the job so far)
// from POST and /latest. "Flags" are what calls established about a number itself:
// { invalid, dnc, warm, reenrich_requested, correct_number }. Calls are shared with the whole tenant team; a job locked
// to another user returns 403 with an "assigned to …" detail.

/** POST /jobs/{id}/phone-verification — log one call on the job's number: status,
 * outcome, outcome details, proof of call, comments and an optional reminder time
 * (reminder_at, ISO), which shows in the caller's notification bell once due.
 * The server re-checks the outcome's required fields and proof (422 otherwise) and
 * applies its side effects (number flags, do-not-call email suppression, referred
 * POC, releasing the job). Returns the saved call view plus `flags` for the number. */
export function logPhoneCall(jobId, {
  phone, phone_source, contact_name, status, outcome, details, proof, remarks, reminder_at, follow_up, called_at,
} = {}) {
  return request(`/jobs/${encodeURIComponent(jobId)}/phone-verification`, {
    method: "POST",
    body: JSON.stringify({
      phone,
      phone_source: phone_source || "",
      contact_name: contact_name || "",
      status,
      outcome: outcome || "",
      details: details || {},
      proof: proof || [],
      remarks: remarks || "",
      reminder_at: reminder_at || null,
      called_at: called_at || null,
      follow_up: !!follow_up,
    }),
  });
}

/** DELETE /jobs/{id}/phone-verification?phone=… — "Clear status" for that number
 * (soft-deletes its calls and closes any open follow-up). Returns { job_id, cleared }. */
export function clearPhoneCall(jobId, phone) {
  return request(`/jobs/${encodeURIComponent(jobId)}/phone-verification${qs({ phone })}`, { method: "DELETE" });
}

/** DELETE /phone-verifications/flags?phone=…&flag=… — admin "Remove flag": clears one
 * call-learned flag ("invalid" | "dnc" | "warm" | "reenrich") from the number; "dnc" also
 * lifts the do-not-call email suppression. Returns { phone, flag, cleared, suppressions_removed }. */
export function removePhoneFlag(phone, flag) {
  return request(`/phone-verifications/flags${qs({ phone, flag })}`, { method: "DELETE" });
}

/** GET /phone-verifications/latest?job_ids=…&phones=… — latest call per job for the
 * visible rows. Returns { items: { job_id: callView }, flags: { phone: flags } }
 * (proof images omitted; flags only for numbers that carry one, covering the calls'
 * numbers and `phones`); jobs locked to other users are omitted. A job with no call
 * of its own may carry its contact's call from another job instead: callView +
 * { inherited: true, source_job_id, source_job_title }. */
export function getPhoneVerifications(jobIds = [], phones = []) {
  const ids = (jobIds || []).filter(Boolean).join(",");
  const nums = (phones || []).filter(Boolean).join(",");
  return request(`/phone-verifications/latest?job_ids=${encodeURIComponent(ids)}&phones=${encodeURIComponent(nums)}`);
}

/** GET /jobs/{id}/phone-verification/history — every call logged on the job, newest
 * first. Returns { job_id, items: [callView] }. */
export function getPhoneCallHistory(jobId) {
  return request(`/jobs/${encodeURIComponent(jobId)}/phone-verification/history`);
}

/** GET /jobs/{id}/phone-verification/siblings?phone=… — the other jobs of this job's
 * contact (same number, matched on its trailing 10 digits, + same company); a call
 * logged here stands for them too unless details.applyToContact is false.
 * Returns { count, uncalled, items: [{ id, job_title, company, assigned_to: {email,
 * name}|null, called }] } (at most 50 items). */
export function getPhoneSiblings(jobId, phone) {
  return request(`/jobs/${encodeURIComponent(jobId)}/phone-verification/siblings${qs({ phone })}`);
}

/* Per-number call history (across jobs, every caller's calls). getPhoneVerifications'
 * response also carries `contacts: { phone: { calls, jobs, latest } }` for the same numbers,
 * where latest = { id, status, outcome, reason, revisit, called_by: {email, name},
 * called_at, job_id, job_title, company, contact_name, phone } — the "Contacted" badge. */

/** GET /phone-verifications/contact-history?phone=…&job_id=… — every call to this number on any
 * job, newest first (matched on its trailing 10 digits). Returns { phone, key, calls, jobs,
 * items: [{ ...latest fields, details, remarks, proof, can_edit }] } — proof `src` is blank
 * unless the viewer owns that log or is an admin. `jobId` (a job carrying the number) is
 * needed when `phone` is masked — see lib/phoneMask.js. */
export function getContactHistory(phone, jobId = "") {
  return request(`/phone-verifications/contact-history${qs({ phone, job_id: jobId })}`);
}

/** GET /phone-verifications/logs/contacts — Phone logs "By contact": one row per number.
 * params: getPhoneLogs' filters + { outcome (latest call's), revisit_due: true|"" }.
 * Returns { items: [{ key, phone, contact_name, company, calls, jobs, first_called_at,
 * latest }], total, page, page_size, scope }. */
export function getPhoneLogContacts(params = {}) {
  return request(`/phone-verifications/logs/contacts${qs(params)}`);
}

/** GET /phone-verifications/logs — logged calls (admins and business leads). Admins see
 * every call in the tenant; a business lead only their own (the backend forces it).
 * params: { status, source (job source, e.g. "LinkedIn Feed"), assignment, reminder, date_from, date_to, tz_offset_min, q, page,
 * page_size, assignee } (date_from/date_to: LOCAL "YYYY-MM-DD" days, both inclusive, with
 * tz_offset_min = new Date().getTimezoneOffset(); every summary tile follows the range;
 * the older `days` still works when no range is sent).
 * (assignee: a user id — admin only; never send it for a business lead, it 403s).
 * (reminder: none | scheduled | delivered | dismissed | called_again | cancelled).
 * Returns { items: [{..., outcome, details, called_by, owner: {id, name, email}|null,
 * reminder: {state, at, due_at, closed_at}}], total, page, page_size, scope: "all"|"own",
 * summary: {total, answered, unanswered, assigned_jobs, called_assigned_jobs, total_phones} }
 * (for scope "own", total_phones is null and assigned_jobs counts only the caller's jobs). */
export function getPhoneLogs(params = {}) {
  return request(`/phone-verifications/logs${qs(params)}`);
}

/** GET /phone-verifications/logs/{id} — one logged call, in the GET /phone-verifications/logs
 * item shape (the Phone logs call page). Admins: any call; business leads: their own.
 * 403 not theirs, 404 missing or cleared. */
export function getPhoneCallLog(logId) {
  return request(`/phone-verifications/logs/${encodeURIComponent(logId)}`);
}

/** DELETE /phone-verifications/logs/{id} — delete one logged call (admins only). A soft
 * delete: it leaves Phone logs, the job's history and the tables; what its outcome set on
 * the number is reversed unless another call still justifies it. Returns
 * { id, job_id, deleted: true }. 403 non-admin, 404 missing / already deleted. */
export function deletePhoneCallLog(logId) {
  return request(`/phone-verifications/logs/${encodeURIComponent(logId)}`, { method: "DELETE" });
}

/** PATCH /phone-verifications/logs/{id} — edit a logged call in place (no new record).
 * body: { status, outcome, details, remarks, proof: [{name, size, type, src}], follow_up,
 * reminder_at (ISO|null) } — the same fields as logPhoneCall. Returns the updated row in
 * the GET /phone-verifications/logs item shape. 403 not allowed, 404 gone, 422 invalid. */
export function updatePhoneCallLog(logId, {
  status, outcome, details, remarks, proof, follow_up, reminder_at, called_at,
} = {}) {
  return request(`/phone-verifications/logs/${encodeURIComponent(logId)}`, {
    method: "PATCH",
    body: JSON.stringify({
      status,
      outcome: outcome || "",
      details: details || {},
      proof: proof || [],
      remarks: remarks || "",
      follow_up: !!follow_up,
      reminder_at: reminder_at || null,
      called_at: called_at || null,
    }),
  });
}

/** GET /phone-verifications/assignees?q=… — business leads to filter Phone logs by
 * (admins only), sorted by name; `q` searches name/email server-side.
 * Returns { items: [{id, name, email}] }. */
export function getPhoneLogAssignees(q = "") {
  return request(`/phone-verifications/assignees${qs({ q })}`);
}

/** GET /phone-verifications/logs/phones — every phone number held (admins only).
 * params: { source: ""|"job"|"company"|"recruiter", q, date_from, date_to, tz_offset_min,
 * page, page_size } (the date range keeps numbers added within it, like the tile).
 * Returns { items: [{phone, source, name, company, job_title, job_id, recruiter_id, added_at}],
 * total, page, page_size, by_source: {job, company, recruiter} }. */
export function getPhoneInventory(params = {}) {
  return request(`/phone-verifications/logs/phones${qs(params)}`);
}

/** GET /phone-verifications/logs/assigned-jobs — every self-assigned job, called or not
 * (admins only). params: { q, assignee, date_from, date_to, tz_offset_min, page, page_size }
 * (assigned within the range). Returns { items: [{job_id, job_title,
 * company, source, assigned_to, assigned_at, note, phone, calls, last_call}], total, page, page_size }. */
export function getAssignedJobs(params = {}) {
  return request(`/phone-verifications/logs/assigned-jobs${qs(params)}`);
}

/** POST /phone-verifications/logs/xlsx — turn export rows into an .xlsx file (admins and
 * business leads).
 * body: { sheet, filename, head: [title], rows: [[cell]] }. Resolves to a Blob. */
export async function exportPhoneLogsXlsx(body) {
  const res = await fetch(`${API_BASE}/phone-verifications/logs/xlsx`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json", "X-Dev-Tenant": getDevTenant() },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    if (res.status === 401) window.dispatchEvent(new Event("auth:logout"));
    let detail = "";
    try { detail = (await res.json())?.detail; } catch { /* not JSON */ }
    throw new ApiError(typeof detail === "string" && detail ? detail : `Excel export failed with status ${res.status}`, res.status, null);
  }
  return res.blob();
}

/** GET /phone-verifications/follow-ups — the current user's due follow-up calls.
 * Returns { due, items: [{...callView, type: "call_followup", contact_name, company, job_title}] }. */
export function getCallFollowUps({ limit } = {}) {
  return request(`/phone-verifications/follow-ups${qs({ limit })}`);
}

/** POST /phone-verifications/follow-ups/{id}/done — dismiss one follow-up reminder. Returns { id, done }. */
export function markFollowUpDone(id) {
  return request(`/phone-verifications/follow-ups/${encodeURIComponent(id)}/done`, { method: "POST" });
}

/** POST /phone-verifications/follow-ups/done-all — dismiss every due follow-up. Returns { updated }. */
export function markAllFollowUpsDone() {
  return request("/phone-verifications/follow-ups/done-all", { method: "POST" });
}

/** GET /harvest-config — current Rule Engine configuration. */
export function getHarvestConfig() {
  return request("/harvest-config");
}

/** PUT /harvest-config — persist a full HarvestConfig object. */
export function saveHarvestConfig(config) {
  return request("/harvest-config", { method: "PUT", body: JSON.stringify(config) });
}

/** PUT /harvest-config/linkedin-account — save ONLY the active LinkedIn account
 * ("1" | "2") used by every LinkedIn run (Jobs + Feed). Admins only (403 otherwise). */
export function setActiveLinkedinAccount(account) {
  return request("/harvest-config/linkedin-account", {
    method: "PUT", body: JSON.stringify({ account }),
  });
}

/** Human message for a failed setActiveLinkedinAccount call. */
export function linkedinAccountErrorText(err) {
  if (err && err.status === 403) return "Only admins can change the active LinkedIn account.";
  return `Could not save the LinkedIn account: ${(err && err.message) || err}`;
}

/** Persist ONLY the schedule block (re-read the latest config, merge, PUT) so the
 * "Automatic scheduled runs" toggle takes effect immediately — the backend re-applies
 * the APScheduler job on PUT — without also saving the page's other unsaved edits. */
export async function saveSchedule(schedule) {
  const latest = await getHarvestConfig();
  return saveHarvestConfig({ ...latest, schedule: { ...latest.schedule, ...schedule } });
}

/** GET /harvest-schedule/status — {enabled, frequency, run_time, timezone, next_run}
 * (next_run is an ISO timestamp from the live scheduler, null when disabled). */
export function getScheduleStatus() {
  return request("/harvest-schedule/status");
}

/** POST /run-harvest-agent — kicks off a background harvest run; returns {job_id, run_id, status}. */
export function runHarvestAgent() {
  return request("/run-harvest-agent", { method: "POST", body: JSON.stringify({ config_id: "active" }) });
}

/** POST /run-harvest-agent/stop — cooperatively stop the in-flight harvest. The
 * run saves the jobs gathered so far, is marked "stopped", and its report email
 * is deferred (merged into the next successful run). Returns {status, job_id,
 * run_id} — status "stopping" when a run was signalled, "idle" when none ran. */
export function stopHarvest() {
  return request("/run-harvest-agent/stop", { method: "POST" });
}

/** GET /run-history — all past harvest runs, newest first. */
export function getRunHistory() {
  return request("/run-history");
}

/** GET /run-history/contact-match — display run_ids of runs with ≥1 job matching
 * ANY of the given contact tokens (array or comma string; same tokens as GET
 * /jobs' `contact`, incl. "resdex"). Returns {contact, run_ids}. */
export function getRunHistoryContactMatch(contact) {
  const tokens = Array.isArray(contact) ? contact.join(",") : contact;
  return request(`/run-history/contact-match${qs({ contact: tokens })}`);
}

/** GET /active-run — whether a harvest is currently running (any source/tab).
 * Returns {active, job_id, run_id, source}. Used to freeze the Run controls. */
export function getActiveRun() {
  return request("/active-run");
}

/** GET /harvest-status/{jobId} — live progress for an in-flight background harvest job. */
export function getHarvestStatus(jobId) {
  return request(`/harvest-status/${jobId}`);
}

/** GET /run-history/{runId} — a single run's summary. */
export function getRunHistoryEntry(runId) {
  return request(`/run-history/${runId}`);
}

/** POST /linkedin-setup-session — opens a Chrome window for one-time manual LinkedIn
 * login for the given account ("1" or "2"). Each account uses its own session file
 * + Chrome profile. Blocks up to 10 min. */
export function setupLinkedinSession(account = "1") {
  return request("/linkedin-setup-session", { method: "POST", body: JSON.stringify({ account }) });
}

/** POST /naukri-setup-session — opens a Chrome window for one-time manual Naukri login. Blocks up to 10 min.
 * Legacy (jobseeker session) — the Rule Engine pages now use the Naukri RECRUITER
 * session calls below; kept exported for any other caller. */
export function setupNaukriSession() {
  return request("/naukri-setup-session", { method: "POST" });
}

// ── Naukri RECRUITER session (dedicated Chrome profile on the server) ─────────

/** GET /naukri-recruiter/status — last known recruiter-session state, cheap (no
 * browser launch). Returns {profile_dir, profile_exists, legacy_session_file_exists,
 * login_window_open, last_check, logged_in}; `last_check` is the last verify/login
 * result ({checked_at, method, logged_in, landed_url, state?, error?, …}) or null. */
export function getNaukriRecruiterStatus() {
  return request("/naukri-recruiter/status");
}

/** POST /naukri-recruiter/login — open a HEADED recruit.naukri.com login window in
 * the background (the human logs in via the Live Browser). Returns immediately with
 * {status: "started"|"busy", message, timeout_s}; poll getNaukriRecruiterStatus()
 * until `logged_in` (or `login_window_open` goes false). timeoutS: 60..1800. */
export function startNaukriRecruiterLogin(timeoutS = 600) {
  return request("/naukri-recruiter/login", { method: "POST", body: JSON.stringify({ timeout_s: timeoutS }) });
}

/** POST /naukri-recruiter/verify — briefly launches the recruiter profile and checks
 * recruit.naukri.com. Returns {status: "ready"|"action_required"|"busy"|"failed", …}.
 * Launches a browser — call only from an explicit user action, never on page load. */
export function verifyNaukriRecruiter() {
  return request("/naukri-recruiter/verify", { method: "POST" });
}

// ── Global "login needed" requests (any login-based source) ──────────────────

/** GET /login-required — pending "a human must log in" requests, cheap (reads one
 * small file server-side, never a browser). Returns {items: [{source, account, kind
 * ("login"|"human_needed"), label, reason, since, waiting_until, action: {type}}],
 * now, login_wait_s}. */
export function getLoginRequired() {
  return request("/login-required");
}

/** POST /login-required/open — "Open Live Browser to log in": starts that source's
 * existing login flow (Naukri recruiter login window / LinkedIn setup session) or,
 * when a run's own browser is waiting, just says to watch the Live Browser. Returns
 * {status: "started"|"live_browser"|"busy"|"failed", open_live_browser, message}. */
export function openLoginRequired({ source, account, kind } = {}) {
  return request("/login-required/open", {
    method: "POST", body: JSON.stringify({ source, account: account || null, kind: kind || null }),
  });
}

/** POST /login-required/dismiss — hide a request (it returns if a run raises it again). */
export function dismissLoginRequired({ source, account, kind } = {}) {
  return request("/login-required/dismiss", {
    method: "POST", body: JSON.stringify({ source, account: account || null, kind: kind || null }),
  });
}

// ── Health ───────────────────────────────────────────────────────────────────

/** GET /health — liveness check. */
export function getHealth() {
  return request("/health");
}

/** GET /health/ready — readiness check. */
export function getHealthReady() {
  return request("/health/ready");
}

/** GET /health/live — Kubernetes liveness probe. */
export function getHealthLive() {
  return request("/health/live");
}

// ── Single-source harvest agents (synchronous — block until the run completes) ─

/** POST /run-linkedin-agent — synchronous LinkedIn-only harvest. Can take minutes. */
export function runLinkedinAgent() {
  return request("/run-linkedin-agent", { method: "POST" });
}

/** GET /linkedin-results — list all saved LinkedIn run files. */
export function getLinkedinResults() {
  return request("/linkedin-results");
}

/** GET /linkedin-results/{runId} — one saved LinkedIn run's full jobs payload. */
export function getLinkedinResult(runId) {
  return request(`/linkedin-results/${runId}`);
}

/** POST /run-naukri-agent — synchronous Naukri-only harvest. Can take minutes. */
export function runNaukriAgent() {
  return request("/run-naukri-agent", { method: "POST" });
}

/** GET /naukri-results — list all saved Naukri run files. */
export function getNaukriResults() {
  return request("/naukri-results");
}

/** GET /naukri-results/{runId} — one saved Naukri run's full jobs payload. */
export function getNaukriResult(runId) {
  return request(`/naukri-results/${runId}`);
}

/** POST /run-dice-agent — synchronous Dice-only harvest. Can take minutes. */
export function runDiceAgent() {
  return request("/run-dice-agent", { method: "POST" });
}

/** GET /dice-results — list all saved Dice run files. */
export function getDiceResults() {
  return request("/dice-results");
}

/** GET /dice-results/{runId} — one saved Dice run's full jobs payload. */
export function getDiceResult(runId) {
  return request(`/dice-results/${runId}`);
}

// ── LinkedIn Home Feed lead harvest (async — 202, then poll GET /harvest-status) ─

/** POST /run-linkedin-feed-agent — start a background LinkedIn vendor-lead harvest
 * (companies looking for staffing / recruitment vendors). `mode` = "both" (Home Feed +
 * post search), "feed" or "search"; omitted → the backend default. Returns
 * {job_id, run_id, mode, queries, status:"running"}. Poll getHarvestStatus.
 * `queries` (optional, max 25) replace the configured post-search phrases for this run —
 * the RFP Discovery page's keyword search; the backend then defaults `mode` to "search". */
export function runLinkedinFeedAgent(mode, queries = []) {
  const params = new URLSearchParams();
  if (mode) params.set("mode", mode);
  queries.forEach((q) => params.append("queries", q));
  const qs = params.toString() ? `?${params}` : "";
  return request(`/run-linkedin-feed-agent${qs}`, { method: "POST" });
}

/** GET /linkedin-feed-results — list all saved vendor-lead runs (each with `mode`). */
export function getLinkedinFeedResults() {
  return request("/linkedin-feed-results");
}

/** GET /linkedin-feed-results/{runId} — one feed run's extracted leads. */
export function getLinkedinFeedResult(runId) {
  return request(`/linkedin-feed-results/${runId}`);
}

// ── Prospect Intelligence (manual prospects.xlsx enrichment) ───────────────────

/** POST /run-prospect-intelligence — enrich a prospects.xlsx file. Synchronous. */
export function runProspectIntelligence({ input_file, concurrency } = {}) {
  const body = {};
  if (input_file) body.input_file = input_file;
  if (concurrency) body.concurrency = concurrency;
  return request("/run-prospect-intelligence", { method: "POST", body: JSON.stringify(body) });
}

/** GET /prospect-results — list all past prospect intelligence runs. */
export function getProspectResults() {
  return request("/prospect-results");
}

/** GET /prospect-results/{runId} — one prospect intelligence run's full output. */
export function getProspectResult(runId) {
  return request(`/prospect-results/${runId}`);
}

// ── Recruiter Contact Discovery (auto-enrich from harvest results) ─────────────

/** POST /run-recruiter-discovery — enrich recruiters found in past harvest runs. Synchronous. */
export function runRecruiterDiscovery({ source_filter, run_ids, max_files, concurrency } = {}) {
  const body = {};
  if (source_filter) body.source_filter = source_filter;
  if (run_ids && run_ids.length) body.run_ids = run_ids;
  if (max_files) body.max_files = max_files;
  if (concurrency) body.concurrency = concurrency;
  return request("/run-recruiter-discovery", { method: "POST", body: JSON.stringify(body) });
}

// ── Recruiter Contact Finder (on-demand Apollo enrichment — /contacts page) ─────

/* Multipart upload helper. The shared request() always sets Content-Type: application/json,
 * which breaks a file upload — here we send FormData with NO Content-Type so the browser
 * sets the multipart boundary itself, while keeping the session cookie + dev-tenant header. */
async function uploadRequest(path, formData) {
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    credentials: "include",
    headers: { "X-Dev-Tenant": getDevTenant() },
    body: formData,
  });
  let body = null;
  try { body = await res.json(); } catch { /* no JSON body */ }
  if (!res.ok) {
    if (res.status === 401 && !path.startsWith("/auth/")) window.dispatchEvent(new Event("auth:logout"));
    const message =
      (body && (body.detail || body.message || (body.error && body.error.message))) ||
      `Request to ${path} failed with status ${res.status}`;
    throw new ApiError(typeof message === "string" ? message : JSON.stringify(message), res.status, body);
  }
  return body;
}

/** POST /recruiter-finder/validate — parse + column-map + validate an upload (no credits). */
export function finderValidate(file) {
  const fd = new FormData();
  fd.append("file", file);
  return uploadRequest("/recruiter-finder/validate", fd);
}

/** POST /recruiter-finder/upload — start a bulk enrichment job; returns {job_id, summary}.
 * `personas` is the ordered "Who to look up" roles (priority order); each is sent as a
 * repeated `personas` form field. `persona` kept for backward compatibility. */
export function finderUpload(file, { persona, personas, reveal } = {}) {
  const fd = new FormData();
  fd.append("file", file);
  const list = Array.isArray(personas) ? personas.filter(Boolean) : [];
  list.forEach((p) => fd.append("personas", p));
  fd.append("persona", persona || list[0] || "");
  fd.append("reveal", reveal || "email");
  return uploadRequest("/recruiter-finder/upload", fd);
}

/** POST /recruiter-finder/search — one synchronous lookup (company→recruiter or known person). */
export function finderSearch(body) {
  return request("/recruiter-finder/search", { method: "POST", body: JSON.stringify(body) });
}

/** POST /recruiter-finder/candidates — list a company's candidates (locked emails, free). */
export function finderCandidates(body) {
  return request("/recruiter-finder/candidates", { method: "POST", body: JSON.stringify(body) });
}

/** POST /recruiter-finder/reveal — reveal emails for hand-picked candidates (1 credit each). */
export function finderRevealSelected(body) {
  return request("/recruiter-finder/reveal", { method: "POST", body: JSON.stringify(body) });
}

/** GET /recruiter-finder/history-log — filterable history of revealed contacts + KPIs. */
export function finderHistoryLog(params = {}) {
  const qs = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") qs.set(k, v); });
  const s = qs.toString();
  return request("/recruiter-finder/history-log" + (s ? "?" + s : ""));
}

/** GET /recruiter-finder/jobs/{jobId} — job status + live counters (poll target). */
export function getFinderJob(jobId) {
  return request(`/recruiter-finder/jobs/${jobId}`);
}

/** GET /recruiter-finder/jobs/{jobId}/items — paginated per-row states.
 * bucket: all | successful | ambiguous | unsuccessful | queued. */
export function getFinderJobItems(jobId, { bucket = "all", page = 1, pageSize = 25 } = {}) {
  const qs = new URLSearchParams({ bucket, page: String(page), page_size: String(pageSize) });
  return request(`/recruiter-finder/jobs/${jobId}/items?${qs.toString()}`);
}

/** POST /recruiter-finder/jobs/{jobId}/retry — re-queue unsuccessful/deferred rows. */
export function retryFinderJob(jobId) {
  return request(`/recruiter-finder/jobs/${jobId}/retry`, { method: "POST" });
}

/** GET /recruiter-finder/usage — per-tenant daily credit gauge + 14-day history. */
export function getFinderUsage() {
  return request("/recruiter-finder/usage");
}

/** GET /recruiter-finder/apollo-credits — Apollo ACCOUNT credits left this billing cycle:
 * {remaining, limit, consumed, cycle_start, cycle_end, as_of, source, stale, exhausted}.
 * `refresh` bypasses the backend's short cache (use after a failed action / when locked). */
export function getFinderApolloCredits({ refresh = false } = {}) {
  return request(`/recruiter-finder/apollo-credits${refresh ? "?refresh=true" : ""}`);
}

/** GET /recruiter-finder/history — recent enrichment jobs for this workspace. */
export function getFinderHistory() {
  return request("/recruiter-finder/history");
}

/** GET /recruiter-finder/recent-contacts — recent Finder-sourced contacts (DB-backed). */
export function getFinderRecentContacts() {
  return request("/recruiter-finder/recent-contacts");
}

/** GET /recruiter-finder/phone-status — poll Apollo's async phone deliveries.
 * Returns {persons: {personId: {phone_status, phone, phone_type, dnc_status}}, items: {…}}. */
export function getFinderPhoneStatus({ personIds = [], itemIds = [] } = {}) {
  const qs = new URLSearchParams();
  if (personIds.length) qs.set("person_ids", personIds.join(","));
  if (itemIds.length) qs.set("item_ids", itemIds.join(","));
  return request(`/recruiter-finder/phone-status?${qs.toString()}`);
}

// ── Outreach (LLM email / LinkedIn generation + send) ──────────────────────────

/** POST /outreach/generate-email — draft a recruiter email; returns {subject, body, from_email, to_email, client_type, tone, fallback_used, template_id, …}.
 * `template` is an id from GET /outreach/templates; empty → the backend picks one. */
export function generateOutreachEmail({ job_id, mode, regenerate, template } = {}) {
  return request("/outreach/generate-email", {
    method: "POST",
    body: JSON.stringify({ job_id, mode, regenerate: !!regenerate, template: template || "" }),
  });
}

/** GET /outreach/templates — initial-email templates; returns {templates: [{id, label}]}. */
export function listOutreachTemplates() {
  return request("/outreach/templates");
}

/** GET /outreach/template-stats — per-template {template_id, label, sent, opened, replied, open_rate, reply_rate}. */
export function getOutreachTemplateStats({ date_from, date_to } = {}) {
  const qs = new URLSearchParams();
  if (date_from) qs.set("date_from", date_from);
  if (date_to) qs.set("date_to", date_to);
  qs.set("tz_offset_min", String(new Date().getTimezoneOffset()));
  return request(`/outreach/template-stats?${qs.toString()}`);
}

/** POST /outreach/generate-linkedin — draft a LinkedIn outreach message; returns {message, fallback_used}. */
export function generateLinkedinMessage({ job_id, regenerate } = {}) {
  return request("/outreach/generate-linkedin", {
    method: "POST",
    body: JSON.stringify({ job_id, regenerate: !!regenerate }),
  });
}

/** POST /outreach/send-email — send the (possibly edited) email; returns {status, error, outreach_id}.
 * status may be "sent" | "failed" | "duplicate" (an initial email already sent; retry with force:true). */
export function sendOutreachEmail({ job_id, to_email, from_email, subject, body, tone, client_type, fallback_used, template_id, parent_outreach_id, force } = {}) {
  return request("/outreach/send-email", {
    method: "POST",
    body: JSON.stringify({
      job_id, to_email, from_email, subject, body, tone, client_type,
      fallback_used: !!fallback_used, template_id: template_id || "",
      parent_outreach_id: parent_outreach_id || null, force: !!force,
    }),
  });
}

/** POST /outreach/generate-followup — draft a follow-up email from the prior outreach;
 * returns the generate-email shape plus {parent_outreach_id}. */
export function generateFollowupEmail({ job_id, parent_outreach_id, mode, regenerate } = {}) {
  return request("/outreach/generate-followup", {
    method: "POST",
    body: JSON.stringify({ job_id, parent_outreach_id: parent_outreach_id || null, mode, regenerate: !!regenerate }),
  });
}

/** POST /outreach/log-linkedin — record a manually-sent LinkedIn message; returns {status, outreach_id}. */
export function logLinkedinSent({ job_id, message } = {}) {
  return request("/outreach/log-linkedin", {
    method: "POST",
    body: JSON.stringify({ job_id, message: message || "" }),
  });
}

/** GET /outreach/status?job_ids=… — latest sent state per job (row icons). Returns a
 * map { job_id: { email?: {...}, linkedin?: {...} } }. */
export function getOutreachStatus(jobIds = []) {
  const ids = (jobIds || []).filter(Boolean).join(",");
  return request(`/outreach/status?job_ids=${encodeURIComponent(ids)}`);
}

/** GET /outreach/history — the outreach thread for a job/recruiter (returns { items }),
 * or the server-paginated + filtered recent list for the Mail logs page (returns
 * { items, total, page, page_size, total_pages }). Pass job_id/recruiter_id for the
 * thread; pass search/company/date_from/date_to/page/page_size for the list. */
export function getOutreachHistory({ job_id, recruiter_id, reply_id, limit, search, company, date_from, date_to, engagement, page, page_size } = {}) {
  const qs = new URLSearchParams();
  if (job_id) qs.set("job_id", job_id);
  if (recruiter_id) qs.set("recruiter_id", recruiter_id);
  if (reply_id) qs.set("reply_id", reply_id);
  if (limit) qs.set("limit", String(limit));
  if (search) qs.set("search", search);
  if (company) qs.set("company", company);
  if (date_from) qs.set("date_from", date_from);
  if (date_to) qs.set("date_to", date_to);
  if (engagement) qs.set("engagement", engagement);
  if (page) qs.set("page", String(page));
  if (page_size) qs.set("page_size", String(page_size));
  // date_from/date_to are LOCAL calendar days; tell the API our offset (UTC − local, minutes).
  qs.set("tz_offset_min", String(new Date().getTimezoneOffset()));
  const q = qs.toString();
  return request(`/outreach/history${q ? `?${q}` : ""}`);
}

/** GET /outreach/suppressed?email=… — whether a recipient has unsubscribed
 * (do-not-contact). Returns { suppressed: bool }. */
export function checkSuppressed(email) {
  return request(`/outreach/suppressed?email=${encodeURIComponent(email || "")}`);
}

/** GET /outreach/stats — whole-dataset engagement counts (incl. `replied`) over the
 * filtered Mail-logs set, so the stat tiles stay accurate under pagination. */
export function getOutreachStats({ search, company, date_from, date_to } = {}) {
  const qs = new URLSearchParams();
  if (search) qs.set("search", search);
  if (company) qs.set("company", company);
  if (date_from) qs.set("date_from", date_from);
  if (date_to) qs.set("date_to", date_to);
  // date_from/date_to are LOCAL calendar days; tell the API our offset (UTC − local, minutes).
  qs.set("tz_offset_min", String(new Date().getTimezoneOffset()));
  const q = qs.toString();
  return request(`/outreach/stats${q ? `?${q}` : ""}`);
}

// ── Inbound replies + notifications ─────────────────────────────────────────────

/** GET /outreach/notifications — unread inbound replies (newest first) + total unread
 * count, for the reply bell + toast. Returns { unread, items:[{id, outreach_id, job_id,
 * recruiter_id, from_name, from_email, company, subject, preview, received_at}] }. */
export function getOutreachNotifications({ limit } = {}) {
  const q = limit ? `?limit=${encodeURIComponent(limit)}` : "";
  return request(`/outreach/notifications${q}`);
}

/** GET /outreach/replies — one page of inbound replies for the Mail-logs Replies
 * (kind="human") or Auto-replies (kind="auto") view. Returns
 * { items, total, page, page_size, total_pages, counts }. */
export function getOutreachReplies({ kind = "human", search, company, date_from, date_to, unread, page, page_size } = {}) {
  const qs = new URLSearchParams();
  qs.set("kind", kind);
  if (search) qs.set("search", search);
  if (company) qs.set("company", company);
  if (date_from) qs.set("date_from", date_from);
  if (date_to) qs.set("date_to", date_to);
  if (unread) qs.set("unread", "true");
  if (page) qs.set("page", String(page));
  if (page_size) qs.set("page_size", String(page_size));
  return request(`/outreach/replies?${qs.toString()}`);
}

/** POST /outreach/replies/{id}/read — mark one reply read (clears it from the bell);
 * pass read=false to restore unread. Returns { status, unread }. */
export function markReplyRead(replyId, read = true) {
  return request(`/outreach/replies/${encodeURIComponent(replyId)}/read?read=${read ? "true" : "false"}`, { method: "POST" });
}

/** POST /outreach/replies/read-all — mark every unread reply read. Returns { status, marked, unread }. */
export function markAllRepliesRead() {
  return request("/outreach/replies/read-all", { method: "POST" });
}

// ── Dynamics 365 lead radar (RFP Discovery page) ─────────────────────────────

/** URLSearchParams with one `key=value` per array element (FastAPI list query params). */
function listQs(params) {
  const usp = new URLSearchParams();
  Object.entries(params || {}).forEach(([k, v]) => {
    (Array.isArray(v) ? v : [v]).forEach((item) => {
      if (item !== undefined && item !== null && item !== "") usp.append(k, item);
    });
  });
  const s = usp.toString();
  return s ? `?${s}` : "";
}

/** GET /dynamic365/connections — the searchable channels for the Connections picker, grouped:
 * [{ group, items: [{ id, name, domain, connected, searchable, search_url, search_method }] }].
 * The "web-search" item also has { locations, default_locations, max_searches }. */
export function getD365Connections() {
  return request("/dynamic365/connections");
}

/** GET /dynamic365/requests — every lead as a table row, best match first. With `keywords`,
 * only rows matching one of them (each tagged with `keyword` / `matchedKeywords`); with
 * `sources`, only those channels. `also` (unstarred keywords) never filters: each row's
 * `alsoKeywords` lists the ones its text also mentions. */
export function getD365Requests({ keywords = [], sources = [], also = [] } = {}) {
  return request(`/dynamic365/requests${listQs({ keywords, sources, also })}`);
}

/** POST /dynamic365/runs — start a background crawl { keywords, optional_keywords, sources,
 * fresh, locations }. `keywords` are the starred ones, searched first;
 * `optionalKeywords` (unstarred) are searched after them, each on its own. `locations` (web search only) is added to its search phrasings; leave it
 * undefined for the server's default (United Arab Emirates), [] for no location. Returns the
 * run ({ id, status, done, total, current, report, error, … }). 409 while another run is
 * active — the body's `detail.run` is that run, so the caller can follow it instead. */
export function startD365Run({ keywords, optionalKeywords = [], sources, fresh = true, locations }) {
  return request("/dynamic365/runs", {
    method: "POST",
    body: JSON.stringify({
      keywords, optional_keywords: optionalKeywords, sources, fresh, ...(locations ? { locations } : {}),
    }),
  });
}

/** GET /dynamic365/web-domains — what web search learned: seller domains it now skips and
 * sites that produced leads: [{ domain, status, vendor_hits, lead_hits, example_url }]. */
export function getD365WebDomains() {
  return request("/dynamic365/web-domains");
}

/** GET /dynamic365/runs/{id} — poll one run. 404 after an API restart (runs are in memory). */
export function getD365Run(runId) {
  return request(`/dynamic365/runs/${encodeURIComponent(runId)}`);
}

/** GET /dynamic365/runs — recent runs, newest first (used to re-attach to a run still in progress). */
export function listD365Runs() {
  return request("/dynamic365/runs");
}

/** POST /dynamic365/leads/{kind}/{id}/outreach — draft a first email for a tender or signal.
 * Returns { to_name, to_email, subject, body, method, caution }. */
export function draftD365Outreach(leadKind, leadId) {
  return request(`/dynamic365/leads/${encodeURIComponent(leadKind)}/${encodeURIComponent(leadId)}/outreach`, {
    method: "POST",
  });
}

// ── Downloads ────────────────────────────────────────────────────────────────

/** GET /download/json — latest combined harvest JSON (URL for direct download). */
export function downloadJsonUrl() {
  return `${API_BASE}/download/json`;
}

/** GET /download/excel — latest combined harvest Excel report (URL for direct download). */
export function downloadExcelUrl() {
  return `${API_BASE}/download/excel`;
}

// request / uploadRequest are also exported for feature-local clients (src/demand/
// demandApi.js) so they share the cookie, dev-tenant header and error handling.
export { ApiError, API_BASE, request, uploadRequest };
