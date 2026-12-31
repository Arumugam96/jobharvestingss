/**
 * RFPDiscovery.jsx — HarvestAgent
 * -----------------------------------------------------------------------------
 * New search page for RFP / tender harvesting.
 *
 *   Field 1 · Keywords     manual multi-add (Enter, comma or Tab commits a keyword;
 *                          paste splits on commas / newlines). Keywords show as
 *                          pills below the input with an empty star; the user
 *                          clicks a star to mark it as a main keyword. Main
 *                          keywords are searched first and at least one is needed;
 *                          unstarred ones are searched after them, while each
 *                          source's limit allows. Every keyword gets its own
 *                          search, and everything a search returns is listed: a tag
 *                          with "?" means the result's text does not mention the
 *                          keyword. Pills animate with FLIP (useFlipList).
 *   Field 2 · Connections  grouped multi-select of the sites where governments
 *                          and companies publish RFPs, plus "LinkedIn posts"
 *                          (LinkedIn post search for the same keywords)
 *
 * API (Dynamics 365 lead radar, ai-harvest-agent/app/dynamic365/routes.py)
 *   GET  /dynamic365/connections   -> the Connections picker
 *   GET  /dynamic365/requests      -> table rows (?keywords=&sources=&also=; also =
 *                                     the unstarred keywords)
 *   POST /dynamic365/runs          -> start a crawl { keywords, sources }; 409 while
 *                                     another run is active (detail.run = that run)
 *   GET  /dynamic365/runs[/{id}]   -> poll progress { status, done, total, current }
 *
 * API (LinkedIn Feed harvest, ai-harvest-agent/app/routes/linkedin_feed_routes.py) —
 * the same run the Source Runs page's "LinkedIn Feed" tab starts, here with keywords:
 *   POST /run-linkedin-feed-agent?mode=&queries=…  -> 202 { job_id, run_id }; 409 while
 *                                     any harvest runs (shared Chrome profile)
 *   GET  /harvest-status/{job_id}  -> poll (pollHarvestJob, src/linkedinFeed.js)
 *   GET  /linkedin-feed-results[/{run_id}] -> keyword runs (custom_queries) + their leads
 */

import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  getD365Connections, getD365Requests, getD365Run, listD365Runs, startD365Run,
  getActiveRun, runLinkedinFeedAgent, getLinkedinFeedResults, getLinkedinFeedResult, ApiError,
} from '../api';
import { openInNewTab } from '../lib/openLink';
import { useHarvestData } from '../HarvestDataContext';
import StopHarvestButton from '../components/StopHarvestModal';
import { PAGE_SIZE_OPTIONS } from '../components/JobsTable';
import { FEED_MODES, feedLeadKind, pollHarvestJob } from '../linkedinFeed';
import { makeStallWatch, STALL_WARN_MSG } from '../stallWatch';
import {
  Search,
  Plus,
  X,
  ChevronDown,
  Check,
  Hash,
  Link2,
  RotateCcw,
  Loader2,
  AlertCircle,
  Inbox,
  Mail,
  Phone,
  Star,
} from 'lucide-react';

/* ── design tokens ────────────────────────────────────────────────────────── */
const T = {
  primary: '#2563EB',
  secondary: '#1E40AF',
  accent: '#F59E0B',
  bg: '#F8FAFC',
  text: '#1E293B',
  muted: '#64748B',
  border: '#E2E8F0',
  surface: '#FFFFFF',
};

const MAX_KEYWORDS = 25; // keywords per search; both run APIs cap the list at 25

/* ── keyword pills ───────────────────────────────────────────────────────────
 * Each keyword is { id, text, starred }. Typed keywords start unstarred; the
 * user clicks a star to mark a main one. Starred keywords are searched first,
 * unstarred ones after them.
 * ------------------------------------------------------------------------- */
let kwSeq = 0;
const newKeyword = (text, starred = false) => ({ id: `kw${++kwSeq}`, text, starred });
const seedKeywords = () => [];
// starred first, then unstarred; stable within a group
const orderKeywords = (list) => [...list].sort((a, b) => b.starred - a.starred);

/* ── LinkedIn source ─────────────────────────────────────────────────────────
 * Not a dynamic365 channel: picking it starts the LinkedIn Feed harvest (post
 * search, one query per keyword, starred first, LI_MAX_QUERIES in all)
 * next to the RFP crawl. Its leads are
 * scraped_jobs rows (source "LinkedIn Feed") mapped onto this table's row shape.
 * ------------------------------------------------------------------------- */
/* Web search (dynamic365 "web-search" channel): open-web LangSearch searches. Each picked
 * location is added to its search phrasings; the server sends the choices and the default
 * (United Arab Emirates) with GET /dynamic365/connections, plus its per-run search cap. */
const WEB_ID = 'web-search';
const SAM_ID = 'sam-gov';
// Channels with their own summary line in the run report (not one line per keyword search)
const RUN_CHANNEL_IDS = [WEB_ID, SAM_ID];
const WEB_LEAD_TYPES = [['tender', 'tender'], ['buyer_request', 'buyer request'], ['buying_news', 'news item'],
  ['vendor', 'vendor page'], ['info', 'article'], ['job', 'job ad'], ['other', 'other page']];

const LI_ID = 'linkedin-posts';
// LinkedIn post search: one query per keyword, starred first, at most this many in all
// (every query keeps the shared harvest browser busy for several more minutes). See
// sources.yaml unstarred_keywords for the RFP sites' own limit.
const LI_MAX_QUERIES = 4;

/** LinkedIn queries for a run, one keyword each: every starred one, then unstarred ones up
 * to LI_MAX_QUERIES. */
const linkedinQueries = (starred, optional) =>
  uniq([...starred, ...optional]).slice(0, Math.max(LI_MAX_QUERIES, starred.length));

const LI_SOURCE = {
  id: LI_ID, name: 'LinkedIn posts', domain: 'linkedin.com', searchable: true, linkedin: true,
};
const LI_GROUP = { group: 'Social · LinkedIn', items: [LI_SOURCE] };
const LI_SAVED_RUNS = 10; // keyword runs whose leads the landing list loads
// The Home Feed takes no keyword, so a keyword search offers post search (default) or both.
const LI_MODES = ['search', 'both'].map((v) => FEED_MODES.find((m) => m.value === v));

/** One LinkedIn Feed lead (GET /linkedin-feed-results/{id}) as a table row. The lead
 * doesn't record which query found it, so the keyword is the first searched keyword
 * its post mentions — or, for a post-search run of a single keyword, that keyword. */
function feedLeadRow(j, queries, mode) {
  const hay = `${j.job_title || ''} ${j.company || ''} ${j.job_description || ''}`.toLowerCase();
  const keyword = queries.find((q) => hay.includes(q.toLowerCase()))
    || (mode === 'search' && queries.length === 1 ? queries[0] : '');
  const conf = Number(j.lead_confidence);
  const match = Number.isFinite(conf) ? Math.round(conf <= 1 ? conf * 100 : conf) : 0;
  return {
    id: `li-${j.id}`,
    lead_kind: 'signal', // a post, not a tender: no deadline / value
    type: feedLeadKind(j.job_type),
    title: j.job_title || 'LinkedIn post',
    ref: [j.employment_type, j.posted_date && `Posted ${j.posted_date}`].filter(Boolean).join(' · '),
    buyer: j.company || '—',
    location: j.location || '',
    sourceName: 'LinkedIn',
    keyword,
    value: null,
    due: null,
    match,
    reasons: ['LLM confidence that the post is a real lead'],
    contactName: j.job_poster_name || '',
    email: j.email_id || '',
    phone: j.contact_number || '',
    sourceUrl: j.job_url || '',
  };
}

/** LinkedIn keyword runs (started from this page, newest first) and the leads of the
 * latest LI_SAVED_RUNS of them, de-duplicated by post. */
async function loadLinkedin() {
  const res = await getLinkedinFeedResults();
  const runs = (res.results || []).filter((r) => r.custom_queries);
  const details = await Promise.all(
    runs.slice(0, LI_SAVED_RUNS).map((r) => getLinkedinFeedResult(r.run_id).catch(() => null))
  );
  const seen = new Set();
  const rows = [];
  details.forEach((d) => {
    (d?.jobs || []).forEach((j) => {
      const key = j.job_url || j.id;
      if (seen.has(key)) return;
      seen.add(key);
      rows.push(feedLeadRow(j, d.queries || [], d.mode));
    });
  });
  return { runs, rows };
}

const uniq = (list) => [...new Set(list)];
/** What to tell the user when SAM.gov refused a run's calls (report.sam.limit_reached): the
 * daily limit, how much was searched, and when to retry (SAM.gov's own time, shown local). */
const samLimitNotice = (sam) => {
  if (!sam?.limit_reached) return null;
  const at = sam.retry_at ? new Date(sam.retry_at) : null;
  const when = at && !Number.isNaN(at.getTime())
    ? `Try again after ${at.toLocaleString(undefined, {
      day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
    })}.`
    : 'Try again after the limit resets.';
  const reach = sam.calls > 1
    ? 'SAM.gov was only partly searched, so some leads may be missing.'
    : 'SAM.gov was not searched.';
  return `${reach} ${when}`;
};
const joinMsg = (prev, msg) => (prev ? `${prev} ${msg}` : msg);
/** Minutes:seconds for the LinkedIn run clock (those runs take minutes, not seconds). */
const fmtClock = (ms) => {
  const s = Math.max(0, Math.round(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
};

/* ── FLIP (First, Last, Invert, Play) for the keyword pills ──────────────────
 * Call capture() right before a state change: it records where every pill is
 * (First). After React commits, the layout effect measures the new spots
 * (Last), translates each pill back (Invert) and animates the transform to 0
 * (Play). Removed pills are cloned into an overlay and faded out; new pills
 * listed in `enter` morph out of the keyword input from where their text was.
 * ------------------------------------------------------------------------- */
const MOVE_EASE = 'cubic-bezier(.2,.8,.2,1)';
const MORPH_EASE = 'cubic-bezier(.3,1.25,.45,1)';
const canAnimate = () =>
  typeof window !== 'undefined' &&
  typeof Element !== 'undefined' &&
  typeof Element.prototype.animate === 'function' &&
  !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

function popStar(pill) {
  if (!pill || !canAnimate()) return;
  pill.querySelector('.rfpd-pill-star svg')?.animate(
    [{ transform: 'scale(1)' }, { transform: 'scale(1.5) rotate(-12deg)' }, { transform: 'scale(.9)' }, { transform: 'none' }],
    { duration: 460, easing: 'ease-out' }
  );
  pill.querySelector('.rfpd-pill-burst')?.animate(
    [{ opacity: 0.7, transform: 'scale(.5)' }, { opacity: 0, transform: 'scale(1.9)' }],
    { duration: 480, easing: 'ease-out' }
  );
}

// The pill starts exactly where its text sat in the input, then grows into a pill.
function morphIn(el, last, src) {
  const textEl = el.querySelector('.rfpd-pill-text');
  if (!textEl) return;
  const t = textEl.getBoundingClientRect();
  const offX = t.left - last.left;
  const k = src.fontPx / (parseFloat(getComputedStyle(textEl).fontSize) || src.fontPx);
  const sx = src.left - last.left - offX * k;
  const sy = src.top + src.height / 2 - (last.top + last.height / 2);
  const rightCrop = Math.max(0, last.width - offX - t.width);
  const duration = 620;
  el.classList.add('is-new');
  const a = el.animate(
    [
      {
        transform: `translate(${sx}px,${sy}px) scale(${k})`,
        backgroundColor: 'transparent',
        borderColor: 'transparent',
        color: T.text,
        clipPath: `inset(0 ${rightCrop}px 0 ${offX}px round 999px)`,
      },
      {
        offset: 0.45,
        transform: `translate(${sx * 0.4}px,${sy * 0.45 - 10}px) scale(${(k + 1.08) / 2})`,
        clipPath: `inset(0 ${rightCrop * 0.5}px 0 ${offX * 0.5}px round 999px)`,
      },
      { transform: 'none', clipPath: 'inset(0 0 0 0 round 999px)' },
    ],
    { duration, delay: src.delay, easing: MORPH_EASE, fill: 'backwards' }
  );
  el.querySelectorAll('.rfpd-pill-star,.rfpd-pill-x').forEach((b) =>
    b.animate([{ opacity: 0, transform: 'scale(.4)' }, { opacity: 1, transform: 'none' }], {
      duration: 260,
      delay: src.delay + duration * 0.55,
      easing: MORPH_EASE,
      fill: 'backwards',
    })
  );
  a.onfinish = a.oncancel = () => el.classList.remove('is-new');
}

function useFlipList(listRef, exitRef, items) {
  const snap = useRef(null);

  const capture = useCallback(
    ({ enter = {}, pop = [] } = {}) => {
      const list = listRef.current;
      const exitLayer = exitRef.current;
      if (!list || !exitLayer) return;
      const first = new Map();
      list.querySelectorAll('[data-flip-id]').forEach((el) =>
        first.set(el.dataset.flipId, { el, rect: el.getBoundingClientRect() })
      );
      snap.current = { first, wrap: exitLayer.getBoundingClientRect(), enter, pop };
    },
    [listRef, exitRef]
  );

  useLayoutEffect(() => {
    const s = snap.current;
    snap.current = null;
    const list = listRef.current;
    const exitLayer = exitRef.current;
    if (!s || !list || !exitLayer) return;
    const now = new Map();
    list.querySelectorAll('[data-flip-id]').forEach((el) => now.set(el.dataset.flipId, el));
    if (!canAnimate()) return;

    // removed pills: a clone fades out where the pill was, while the rest close the gap
    s.first.forEach(({ el, rect }, id) => {
      if (now.has(id)) return;
      const ghost = el.cloneNode(true);
      ghost.removeAttribute('data-flip-id');
      Object.assign(ghost.style, {
        position: 'absolute',
        margin: '0',
        left: `${rect.left - s.wrap.left}px`,
        top: `${rect.top - s.wrap.top}px`,
        width: `${rect.width}px`,
      });
      exitLayer.appendChild(ghost);
      ghost.animate(
        [{ opacity: 1, transform: 'scale(1)' }, { opacity: 0, transform: 'scale(.6)' }],
        { duration: 240, easing: 'cubic-bezier(.4,0,1,1)', fill: 'forwards' }
      ).onfinish = () => ghost.remove();
    });

    let fresh = 0;
    now.forEach((el, id) => {
      el.getAnimations().forEach((a) => a.cancel()); // interrupt mid-flight moves
      const last = el.getBoundingClientRect();
      const f = s.first.get(id);
      if (f) {
        const dx = f.rect.left - last.left;
        const dy = f.rect.top - last.top;
        if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) {
          el.animate([{ transform: `translate(${dx}px,${dy}px)` }, { transform: 'none' }], {
            duration: 420,
            easing: MOVE_EASE,
          });
        }
      } else if (s.enter[id]) {
        morphIn(el, last, s.enter[id]);
      } else {
        el.animate([{ opacity: 0, transform: 'scale(.7)' }, { opacity: 1, transform: 'none' }], {
          duration: 320,
          delay: fresh++ * 45,
          easing: MORPH_EASE,
          fill: 'backwards',
        });
      }
    });
    s.pop.forEach((id) => popStar(now.get(id)));
  }, [items, listRef, exitRef]);

  return capture;
}

/* ── data ────────────────────────────────────────────────────────────────────
 * Connections and rows come from the Dynamics 365 lead radar API
 * (ai-harvest-agent/app/dynamic365). GET /dynamic365/connections returns
 * [{ group, items: [{ id, name, domain, connected, … }] }] — the shape this
 * picker renders — and GET /dynamic365/requests the table rows (row shape:
 * discovery.py _tender_row / _signal_row).
 * ------------------------------------------------------------------------- */
const POLL_MS = 2000;

/** Days until a deadline; null when the notice has no published closing date. */
const daysUntil = (iso) =>
  iso ? Math.ceil((new Date(`${iso}T23:59:59`).getTime() - Date.now()) / 864e5) : null;

/** Still open first, undated / planned / renewals next, already closed last. */
const openRank = (row) => {
  if (row.type === 'Closed') return 2;
  if (row.type === 'Renewal' || row.type === 'Planned') return 1;
  const d = daysUntil(row.due);
  if (d === null) return 1;
  return d < 0 ? 2 : 0;
};

const fmtMoney = (v, cur, locale) =>
  new Intl.NumberFormat(locale, {
    style: 'currency',
    currency: cur,
    notation: 'compact',
    maximumFractionDigits: 1,
  }).format(v);

const fmtDate = (iso) =>
  new Date(`${iso}T00:00:00`).toLocaleDateString('en-GB', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  });

const fmtSecs = (ms) => `${(ms / 1000).toFixed(1)}s`;

/* ── filters ──────────────────────────────────────────────────────────────── */
const DEADLINE_OPTIONS = [
  { value: 'any', label: 'Any deadline' },
  { value: '7', label: 'Closing within 7 days' },
  { value: '30', label: 'Closing within 30 days' },
  { value: 'open', label: 'Still open' },
  { value: 'none', label: 'No deadline published' },
  { value: 'closed', label: 'Already closed' },
];

const CONTACT_OPTIONS = [
  { value: 'any', label: 'Any contact' },
  { value: 'email', label: 'Email published' },
  { value: 'phone', label: 'Phone published' },
  { value: 'none', label: 'No contact published' },
];

function passesContact(row, mode) {
  if (mode === 'any') return true;
  if (mode === 'email') return Boolean(row.email);
  if (mode === 'phone') return Boolean(row.phone);
  return !row.email && !row.phone;
}

function passesDeadline(row, mode) {
  if (mode === 'any') return true;
  const d = daysUntil(row.due);
  if (mode === 'none') return d === null;
  if (d === null) return false;
  if (mode === 'closed') return d < 0;
  if (mode === 'open') return d >= 0;
  return d >= 0 && d <= Number(mode);
}

/** Distinct values of one field across the results, with a count each. */
function facet(rows, key) {
  const m = new Map();
  rows.forEach((r) => m.set(r[key], (m.get(r[key]) || 0) + 1));
  return [...m.entries()]
    .sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])))
    .map(([value, count]) => ({ value, count }));
}

/** Like facet(), for a list-valued field: each value a row lists counts that row once. */
function facetMany(rows, getList) {
  const m = new Map();
  rows.forEach((r) => new Set(getList(r)).forEach((v) => m.set(v, (m.get(v) || 0) + 1)));
  return [...m.entries()]
    .sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])))
    .map(([value, count]) => ({ value, count }));
}

/** The keyword tags a row shows: the starred keywords that found it (all of them). */
const rowKeywords = (row) => row.matchedKeywords || (row.keyword ? [row.keyword] : []);
/** Unstarred keywords tagged on the row (GET /dynamic365/requests: the strong / medium ones
 * among the page's unstarred pills and the ones whose search found it). */
const rowAlso = (row) => row.alsoKeywords || [];
const alsoKeyOf = (list) => list.join('\n');

function Facet({ id, label, options, selected, openId, setOpenId, onPick, single }) {
  const ref = useRef(null);
  const open = openId === id;

  useEffect(() => {
    if (!open) return;
    const onDown = (e) => {
      if (ref.current && !ref.current.contains(e.target)) setOpenId(null);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') setOpenId(null);
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open, setOpenId]);

  if (!options.length) return null;
  const active = single ? selected !== 'any' : selected.length > 0;
  const current = single ? options.find((o) => o.value === selected) : null;

  return (
    <div className="rfpd-facet" ref={ref}>
      <button
        type="button"
        className={`rfpd-fbtn${active ? ' is-on' : ''}${open ? ' is-open' : ''}`}
        aria-expanded={open}
        onClick={() => setOpenId(open ? null : id)}
      >
        {single && active ? current?.label ?? label : label}
        {!single && active && <span className="rfpd-fn">{selected.length}</span>}
        <ChevronDown size={13} strokeWidth={2.4} />
      </button>

      {open && (
        <div className="rfpd-fpop">
          {options.map((o) => {
            const on = single ? selected === o.value : selected.includes(o.value);
            return (
              <button
                type="button"
                key={String(o.value)}
                className={`rfpd-fopt${on ? ' is-on' : ''}`}
                onClick={() => {
                  onPick(o.value);
                  if (single) setOpenId(null);
                }}
              >
                <span className="rfpd-fbox">{on && <Check size={10} strokeWidth={3.6} />}</span>
                <span className="rfpd-flabel">{o.label ?? o.value}</span>
                {o.count != null && <span className="rfpd-fcount">{o.count}</span>}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

/* ── requests table ───────────────────────────────────────────────────────── */

const PILL = { display: 'inline-block', padding: '2px 9px', borderRadius: 6, fontSize: 12, fontWeight: 600, whiteSpace: 'nowrap' };
const DUE_TONE = {
  ok: { color: '#047857', background: '#ECFDF3' },
  soon: { color: '#B45309', background: '#FFFBEB' },
  closed: { color: '#64748B', background: '#F1F5F9' },
  tbc: { color: '#64748B', background: '#F8FAFC' },
};

function dueBadge(row) {
  if (row.type === 'Closed') return { tone: 'closed', text: row.due ? `Closed · ${fmtDate(row.due)}` : 'Closed' };
  const left = daysUntil(row.due);
  // News / forum signals rarely carry a deadline; that is not "to be confirmed".
  if (left === null) return { tone: 'tbc', text: row.lead_kind === 'signal' ? '—' : 'TBC' };
  // Renewal rows: `due` is when the contract is next expected to be competed.
  if (row.dueKind === 'renewal') {
    return left < 0
      ? { tone: 'closed', text: `Term ended ${fmtDate(row.due)}` }
      : { tone: left <= 180 ? 'soon' : 'ok', text: `Renews ${fmtDate(row.due)}` };
  }
  if (left < 0) return { tone: 'closed', text: `Closed ${fmtDate(row.due)}` };
  if (left <= 7) return { tone: 'soon', text: `${fmtDate(row.due)} · ${left}d left` };
  return { tone: 'ok', text: fmtDate(row.due) };
}

function matchTone(m) {
  if (m >= 90) return { color: '#047857', background: '#ECFDF3' };
  if (m >= 80) return { color: '#1D4ED8', background: '#EFF6FF' };
  return { color: '#64748B', background: '#F1F5F9' };
}

function SkeletonTr({ cols }) {
  return (
    <tr>
      {Array.from({ length: cols }, (_, i) => (
        <td key={i} className="ha-td">
          <div className="rfpd-sk" style={{ width: i === 0 ? '80%' : '60%', height: 12 }} />
        </td>
      ))}
    </tr>
  );
}

const TAG_WHY = {
  strong: 'its search found this lead, or it is in the title',
  medium: 'mentioned more than once',
  unconfirmed: 'its search returned this result, but the text does not mention it',
};

/** The lead's most relevant keyword tags (server `tags`, at most 3): starred keywords that
 * found it, then "+" tags for unstarred ones. LinkedIn rows have no `tags`: their keyword. */
function KeywordTags({ row }) {
  const tags = row.tags || rowKeywords(row).map((keyword) => ({ keyword, starred: true }));
  if (!tags.length) return '—';
  return (
    <div className="rfpd-kwcell">
      {tags.map((t) => (t.starred
        ? (
          <span key={`m:${t.keyword}`} className={`rfpd-kwtag${t.strength === 'unconfirmed' ? ' is-also' : ''}`}
            title={t.strength === 'unconfirmed' ? `${t.keyword}: ${TAG_WHY.unconfirmed}` : t.keyword}>
            {t.keyword}{t.strength === 'unconfirmed' ? ' ?' : ''}
          </span>
        )
        : (
          <span key={`a:${t.keyword}`} className="rfpd-kwtag is-also"
            title={`Unstarred keyword: ${TAG_WHY[t.strength] || 'mentioned'}`}>
            +{t.keyword}{t.strength === 'unconfirmed' ? ' ?' : ''}
          </span>
        )))}
    </div>
  );
}

function RequestTr({ row, onOpen }) {
  const due = dueBadge(row);
  const closed = due.tone === 'closed';
  const stop = (e) => e.stopPropagation();
  return (
    <tr className="ha-row" onClick={onOpen ? () => onOpen(row) : undefined}
      style={{ cursor: onOpen ? 'pointer' : 'default', opacity: closed ? 0.6 : 1 }}>
      <td className="ha-td">
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 4 }}>
          <span className="rfpd-tag">{row.type}</span>
          {row.sample && <span className="rfpd-sample">sample</span>}
        </div>
        <div style={{ fontWeight: 600, color: T.text, lineHeight: 1.35 }}>{row.title}</div>
        {row.ref && <div style={{ fontSize: 12, color: T.muted, marginTop: 3 }}>{row.ref}</div>}
      </td>
      <td className="ha-td">
        <div style={{ color: T.text }}>{row.buyer}</div>
        <div style={{ fontSize: 12, color: T.muted, marginTop: 3 }}>{row.location}</div>
      </td>
      <td className="ha-td" style={{ color: T.text, whiteSpace: 'nowrap' }}>{row.sourceName}</td>
      <td className="ha-td"><KeywordTags row={row} /></td>
      <td className="ha-td" style={{ fontWeight: 600, color: T.text, whiteSpace: 'nowrap' }}>
        {row.value ? fmtMoney(row.value, row.currency, row.locale) : '—'}
      </td>
      <td className="ha-td"><span style={{ ...PILL, ...DUE_TONE[due.tone] }}>{due.text}</span></td>
      <td className="ha-td">
        <span style={{ ...PILL, ...matchTone(row.match) }} title={(row.reasons || []).join('\n') || undefined}>
          {row.match}%
        </span>
      </td>
      <td className="ha-td" style={{ fontSize: 12.5 }}>
        {row.contactName && <div style={{ color: T.text, marginBottom: 3 }}>{row.contactName}</div>}
        {row.email && (
          <a className="rfpd-clink" href={`mailto:${row.email}`} onClick={stop} style={{ display: 'flex', marginBottom: 2 }}>
            <Mail size={12} strokeWidth={2} /> {row.email}
          </a>
        )}
        {row.phone && (
          <a className="rfpd-clink" href={`tel:${row.phone.replace(/[^+\d]/g, '')}`} onClick={stop} style={{ display: 'flex' }}>
            <Phone size={12} strokeWidth={2} /> {row.phone}
          </a>
        )}
        {!row.email && !row.phone && !row.contactName && <span style={{ color: '#94A3B8' }}>—</span>}
      </td>
    </tr>
  );
}

/* ── styles ───────────────────────────────────────────────────────────────── */
const CSS = `
.rfpd-root{color:${T.text};
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;
  -webkit-font-smoothing:antialiased;padding:16px 24px 48px;}
.rfpd-shell{max-width:720px;margin:0 auto;}

.rfpd-head{margin-bottom:28px;}
.rfpd-title{font-size:24px;font-weight:650;letter-spacing:-.02em;margin:0 0 6px;}
.rfpd-sub{font-size:14px;color:${T.muted};margin:0;line-height:1.5;}

.rfpd-card{background:${T.surface};border:1px solid ${T.border};border-radius:12px;
  padding:28px;box-shadow:0 1px 2px rgba(15,23,42,.04);}

.rfpd-overlay{position:fixed;inset:0;z-index:1000;background:rgba(15,23,42,.45);
  -webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px);display:flex;justify-content:center;
  align-items:flex-start;padding:7vh 16px 24px;overflow-y:auto;}
.rfpd-modal{width:100%;max-width:620px;background:#fff;border-radius:12px;color:${T.text};
  box-shadow:0 20px 50px rgba(15,23,42,.3);font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;}
.rfpd-mhead{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:16px 22px;border-bottom:1px solid ${T.border};}
.rfpd-mtitle{display:inline-flex;align-items:center;gap:8px;font-size:15px;font-weight:600;}
.rfpd-msub{margin:3px 0 0;font-size:12.5px;color:${T.muted};}
.rfpd-mclose{width:30px;height:30px;flex:none;border:0;background:transparent;border-radius:6px;color:${T.muted};
  display:flex;align-items:center;justify-content:center;cursor:pointer;}
.rfpd-mclose:hover{background:#F1F5F9;color:${T.text};}
.rfpd-mbody{padding:20px 22px;}
.rfpd-modal .rfpd-foot{margin-top:0;padding:13px 22px;border-top:1px solid ${T.border};background:#F8FAFC;border-radius:0 0 12px 12px;}
.rfpd-modal .rfpd-field + .rfpd-field{margin-top:22px;padding-top:22px;}
.rfpd-field + .rfpd-field{margin-top:28px;padding-top:28px;border-top:1px solid ${T.border};}
.rfpd-label{display:flex;align-items:center;gap:7px;font-size:13px;font-weight:600;margin-bottom:5px;}
.rfpd-label svg{color:${T.muted};}
.rfpd-req{color:${T.accent};font-weight:700;}
.rfpd-hint{font-size:12.5px;color:${T.muted};margin:0 0 12px;line-height:1.5;}
.rfpd-count{margin-left:auto;font-size:11.5px;font-weight:500;color:${T.muted};
  font-variant-numeric:tabular-nums;}

/* keywords */
.rfpd-kwbox{display:flex;flex-wrap:wrap;align-items:center;gap:7px;min-height:46px;
  padding:8px 10px;background:${T.surface};border:1px solid ${T.border};border-radius:9px;
  cursor:text;transition:border-color .15s,box-shadow .15s;}
.rfpd-kwbox.is-focus{border-color:${T.primary};box-shadow:0 0 0 3px rgba(37,99,235,.12);}
.rfpd-chip{display:inline-flex;align-items:center;gap:6px;height:27px;padding:0 6px 0 10px;
  background:#EFF6FF;color:${T.secondary};border:1px solid #DBEAFE;border-radius:999px;
  font-size:12.5px;font-weight:500;max-width:100%;}
.rfpd-chip span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.rfpd-chip-x{display:grid;place-items:center;width:16px;height:16px;flex:none;border:0;padding:0;
  background:transparent;color:#93A9D8;border-radius:50%;cursor:pointer;transition:.12s;}
.rfpd-chip-x:hover{background:#DBEAFE;color:${T.secondary};}
.rfpd-kwinput{flex:1;min-width:130px;height:28px;border:0;outline:0;background:transparent;
  font-size:13.5px;color:${T.text};font-family:inherit;}
.rfpd-kwinput::placeholder{color:#94A3B8;}
.rfpd-add{display:inline-flex;align-items:center;gap:4px;height:27px;padding:0 10px;border-radius:999px;
  border:1px dashed ${T.border};background:transparent;color:${T.muted};font-size:12px;
  font-weight:500;font-family:inherit;cursor:pointer;transition:.12s;}
.rfpd-add:hover{border-color:${T.primary};color:${T.primary};background:#EFF6FF;}
.rfpd-add:disabled{opacity:.4;cursor:not-allowed;}

/* keyword pills (FLIP-animated, see useFlipList) */
.rfpd-pillhead{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:14px 0 8px;font-size:11.5px;color:${T.muted};}
.rfpd-pillhead svg{color:${T.primary};flex:none;}
.rfpd-pillhead-dot{width:3px;height:3px;border-radius:50%;background:#94A3B8;}
.rfpd-pillrail{position:relative;}
.rfpd-pills{display:flex;flex-wrap:wrap;gap:7px;}
.rfpd-pillexit{position:absolute;inset:0;pointer-events:none;}
.rfpd-pill{position:relative;display:inline-flex;align-items:center;gap:6px;height:29px;padding:0 6px 0 5px;
  max-width:100%;border-radius:999px;border:1px solid ${T.border};background:#F8FAFC;color:${T.muted};
  font-size:12.5px;font-weight:500;transform-origin:0 50%;
  transition:background-color .22s,border-color .22s,color .22s;}
.rfpd-pill.is-on{background:#EFF6FF;border-color:#BFDBFE;color:${T.secondary};}
.rfpd-pill.is-new{z-index:5;}
.rfpd-pill-text{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;}
.rfpd-pill-star,.rfpd-pill-x{display:grid;place-items:center;flex:none;border:0;padding:0;
  background:transparent;color:#94A3B8;border-radius:50%;cursor:pointer;transition:background-color .12s,color .12s;}
.rfpd-pill-star{position:relative;width:20px;height:20px;}
.rfpd-pill-star:hover{color:${T.primary};background:#DBEAFE;}
.rfpd-pill.is-on .rfpd-pill-star{color:${T.primary};}
/* no keyword starred yet: the empty stars pulse to show where to click */
.rfpd-pills.needs-star .rfpd-pill:not(.is-on) .rfpd-pill-star{color:${T.primary};animation:rfpd-starcue 1.6s ease-in-out 3;}
@keyframes rfpd-starcue{0%,100%{box-shadow:0 0 0 0 rgba(37,99,235,0);}50%{box-shadow:0 0 0 4px rgba(37,99,235,.2);}}
.rfpd-pill-burst{position:absolute;inset:0;border-radius:50%;border:2px solid ${T.primary};opacity:0;pointer-events:none;}
.rfpd-pill-x{width:17px;height:17px;}
.rfpd-pill-x:hover{background:#DBEAFE;color:${T.secondary};}
.rfpd-kwnote{min-height:18px;margin-top:8px;font-size:12px;color:${T.muted};}
.rfpd-kwnote.is-warn{color:#B45309;}
.rfpd-kwplan{margin-top:4px;font-size:12px;color:${T.muted};line-height:1.5;}
.rfpd-kwplan b{color:${T.text};font-weight:600;}
@media (prefers-reduced-motion:reduce){.rfpd-pill{transition:none;}.rfpd-pill-star{animation:none !important;}}

/* LinkedIn source: post-search mode picker under the Connections field */
.rfpd-limode{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:10px;padding:10px 12px;
  border:1px solid ${T.border};border-radius:9px;background:#F8FAFC;font-size:12.5px;color:${T.muted};}
.rfpd-limode b{color:${T.text};font-weight:600;}
.rfpd-limode select{height:30px;padding:0 8px;border:1px solid ${T.border};border-radius:7px;background:#fff;
  color:${T.text};font-family:inherit;font-size:12.5px;}
.rfpd-limode.is-warn{border-color:#FDE68A;background:#FFFBEB;color:#B45309;}
.rfpd-locs{display:flex;flex-wrap:wrap;align-items:center;gap:7px;}
.rfpd-loc{display:inline-flex;align-items:center;gap:5px;height:28px;padding:0 11px;border-radius:999px;
  border:1px solid ${T.border};background:#fff;color:${T.muted};font-family:inherit;font-size:12.5px;cursor:pointer;transition:.12s;}
.rfpd-loc:hover{border-color:${T.primary};color:${T.primary};}
.rfpd-loc.is-on{border-color:${T.primary};background:#EFF6FF;color:${T.primary};font-weight:600;}
.rfpd-locinput{height:28px;min-width:150px;padding:0 10px;border:1px dashed ${T.border};border-radius:999px;
  font-family:inherit;font-size:12.5px;color:${T.text};outline:0;background:transparent;}
.rfpd-locinput:focus{border-color:${T.primary};border-style:solid;}
.rfpd-webplan{margin-top:10px;font-size:12px;color:${T.muted};}
.rfpd-webplan b{color:${T.text};font-weight:600;}

/* connections */
.rfpd-sel{position:relative;}
.rfpd-trigger{display:flex;align-items:center;gap:10px;width:100%;min-height:46px;padding:8px 12px;
  background:${T.surface};border:1px solid ${T.border};border-radius:9px;cursor:pointer;
  font-family:inherit;font-size:13.5px;color:${T.text};text-align:left;
  transition:border-color .15s,box-shadow .15s;}
.rfpd-trigger:hover{border-color:#CBD5E1;}
.rfpd-trigger.is-open{border-color:${T.primary};box-shadow:0 0 0 3px rgba(37,99,235,.12);}
.rfpd-trigger-ph{color:#94A3B8;}
.rfpd-trigger-val{flex:1;font-weight:500;}
.rfpd-caret{flex:none;color:${T.muted};transition:transform .18s;}
.rfpd-trigger.is-open .rfpd-caret{transform:rotate(180deg);}

.rfpd-panel{position:absolute;z-index:40;top:calc(100% + 6px);left:0;right:0;
  background:${T.surface};border:1px solid ${T.border};border-radius:11px;
  box-shadow:0 12px 32px rgba(15,23,42,.13);overflow:hidden;}
.rfpd-search{display:flex;align-items:center;gap:8px;padding:10px 12px;border-bottom:1px solid ${T.border};}
.rfpd-search svg{color:${T.muted};flex:none;}
.rfpd-search input{flex:1;border:0;outline:0;background:transparent;font-size:13px;
  color:${T.text};font-family:inherit;}
.rfpd-search input::placeholder{color:#94A3B8;}

.rfpd-list{max-height:304px;overflow-y:auto;padding:4px 0;}
.rfpd-grouphd{display:flex;align-items:center;gap:8px;padding:9px 12px 5px;
  font-size:10.5px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:#94A3B8;}
.rfpd-groupall{margin-left:auto;border:0;background:transparent;padding:2px 4px;
  font-family:inherit;font-size:10.5px;font-weight:700;letter-spacing:.04em;color:${T.primary};
  cursor:pointer;border-radius:4px;text-transform:uppercase;}
.rfpd-groupall:hover{background:#EFF6FF;}

.rfpd-opt{display:flex;align-items:center;gap:10px;width:100%;padding:7px 12px;border:0;
  background:transparent;cursor:pointer;text-align:left;font-family:inherit;}
.rfpd-opt.is-active{background:#F1F5F9;}
.rfpd-box{flex:none;display:grid;place-items:center;width:17px;height:17px;border-radius:5px;
  border:1.5px solid #CBD5E1;background:${T.surface};color:#fff;transition:.12s;}
.rfpd-opt.is-on .rfpd-box{background:${T.primary};border-color:${T.primary};}
.rfpd-opt-main{flex:1;min-width:0;display:block;}
.rfpd-opt-name{display:block;font-size:13px;font-weight:500;color:${T.text};line-height:1.35;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.rfpd-opt-dom{display:block;font-size:11.5px;color:${T.muted};line-height:1.35;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.rfpd-status{flex:none;display:inline-flex;align-items:center;gap:5px;font-size:10.5px;
  font-weight:600;color:${T.muted};}
.rfpd-dot{width:6px;height:6px;border-radius:50%;background:#CBD5E1;}
.rfpd-dot.is-live{background:#16A34A;}
.rfpd-empty{padding:22px 12px;text-align:center;font-size:12.5px;color:${T.muted};}

.rfpd-panelft{display:flex;align-items:center;gap:10px;padding:9px 12px;
  border-top:1px solid ${T.border};background:#FAFBFC;font-size:11.5px;color:${T.muted};}
.rfpd-linkbtn{margin-left:auto;border:0;background:transparent;padding:0;font-family:inherit;
  font-size:11.5px;font-weight:600;color:${T.primary};cursor:pointer;}
.rfpd-linkbtn:hover{text-decoration:underline;}
.rfpd-linkbtn:disabled{color:#CBD5E1;cursor:not-allowed;text-decoration:none;}

.rfpd-selected{display:flex;flex-wrap:wrap;gap:7px;margin-top:10px;}
.rfpd-schip{display:inline-flex;align-items:center;gap:6px;height:26px;padding:0 6px 0 9px;
  background:#F8FAFC;border:1px solid ${T.border};border-radius:7px;font-size:12px;color:${T.text};}
.rfpd-schip .rfpd-dot{margin-right:1px;}

/* footer */
.rfpd-foot{display:flex;align-items:center;gap:12px;margin-top:28px;padding-top:20px;
  border-top:1px solid ${T.border};}
.rfpd-warn{display:flex;align-items:center;gap:6px;font-size:12px;color:${T.accent};}
.rfpd-alert{display:flex;align-items:center;gap:8px;padding:10px 14px;border:1px solid #FECACA;
  background:#FEF2F2;color:#991B1B;border-radius:8px;font-size:13px;}
.rfpd-alert span{flex:1;}
.rfpd-scope{display:flex;align-items:center;gap:8px;padding:10px 14px;border:1px solid #BFDBFE;
  background:#EFF6FF;color:${T.secondary};border-radius:8px;font-size:13px;}
.rfpd-scope span{flex:1;}
.rfpd-spacer{flex:1;}
.rfpd-btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;height:38px;
  padding:0 16px;border-radius:8px;font-family:inherit;font-size:13.5px;font-weight:600;
  cursor:pointer;transition:.15s;}
.rfpd-ghost{border:1px solid ${T.border};background:${T.surface};color:${T.muted};}
.rfpd-ghost:hover:not(:disabled){border-color:#CBD5E1;color:${T.text};}
.rfpd-primary{border:1px solid ${T.primary};background:${T.primary};color:#fff;
  box-shadow:0 1px 2px rgba(37,99,235,.25);}
.rfpd-primary:hover:not(:disabled){background:${T.secondary};border-color:${T.secondary};}
.rfpd-btn:disabled{opacity:.45;cursor:not-allowed;box-shadow:none;}
.rfpd-spin{animation:rfpd-rot .8s linear infinite;}
@keyframes rfpd-rot{to{transform:rotate(360deg);}}

/* filter bar */
.rfpd-filters{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-bottom:12px;padding:0 2px;}
.rfpd-facet{position:relative;}
.rfpd-fbtn{display:inline-flex;align-items:center;gap:6px;height:30px;padding:0 9px 0 11px;
  border:1px solid ${T.border};border-radius:7px;background:${T.surface};color:${T.muted};
  font-family:inherit;font-size:12.5px;font-weight:600;cursor:pointer;transition:.14s;}
.rfpd-fbtn:hover{border-color:#CBD5E1;color:${T.text};}
.rfpd-fbtn.is-on{border-color:#BFDBFE;background:#EFF6FF;color:${T.secondary};}
.rfpd-fbtn.is-open{border-color:${T.primary};box-shadow:0 0 0 3px rgba(37,99,235,.11);}
.rfpd-fbtn svg{opacity:.7;}
.rfpd-fn{display:grid;place-items:center;min-width:16px;height:16px;padding:0 4px;border-radius:4px;
  background:${T.primary};color:#fff;font-size:10.5px;font-weight:700;}

.rfpd-fpop{position:absolute;z-index:45;top:calc(100% + 5px);left:0;min-width:230px;max-width:340px;
  max-height:258px;overflow-y:auto;padding:4px;background:${T.surface};border:1px solid #CBD5E1;
  border-radius:9px;box-shadow:0 12px 30px -8px rgba(15,23,42,.22);}
.rfpd-fopt{display:flex;align-items:center;gap:9px;width:100%;padding:6px 7px;border:0;border-radius:6px;
  background:transparent;text-align:left;font-family:inherit;cursor:pointer;}
.rfpd-fopt:hover{background:${T.bg};}
.rfpd-fbox{flex:none;display:grid;place-items:center;width:15px;height:15px;border-radius:4px;
  border:1.5px solid #CBD5E1;background:${T.surface};color:#fff;}
.rfpd-fopt.is-on .rfpd-fbox{background:${T.primary};border-color:${T.primary};}
.rfpd-flabel{flex:1;min-width:0;padding-right:6px;font-size:12.5px;color:${T.text};
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.rfpd-fcount{flex:none;font-size:11px;font-weight:600;color:${T.muted};font-variant-numeric:tabular-nums;}
.rfpd-fclear{border:0;background:transparent;padding:0 6px;font-family:inherit;font-size:12.5px;
  font-weight:600;color:${T.primary};cursor:pointer;}
.rfpd-fclear:hover{text-decoration:underline;}

/* results page */
.rfpd-back{display:inline-flex;align-items:center;gap:6px;margin-bottom:16px;padding:6px 11px 6px 8px;
  border:1px solid ${T.border};border-radius:999px;background:${T.surface};color:${T.muted};
  font-family:inherit;font-size:12.5px;font-weight:600;cursor:pointer;transition:.14s;}
.rfpd-back:hover{border-color:#CBD5E1;color:${T.text};}
.rfpd-query{display:flex;flex-wrap:wrap;align-items:center;gap:6px;}
.rfpd-qchip{display:inline-flex;align-items:center;height:24px;padding:0 10px;border-radius:999px;
  background:#EFF6FF;border:1px solid #DBEAFE;color:${T.secondary};font-size:12.5px;font-weight:500;}
.rfpd-qmeta{font-size:12.5px;color:${T.muted};}
.rfpd-viewlink{border:0;background:transparent;padding:0 4px;font-family:inherit;font-size:13px;
  font-weight:600;color:${T.primary};cursor:pointer;}
.rfpd-viewlink:hover{text-decoration:underline;}

/* run progress */
.rfpd-run{background:${T.surface};border:1px solid ${T.border};border-radius:10px;
  padding:14px 16px;margin-bottom:12px;}
.rfpd-runtop{display:flex;align-items:center;gap:9px;}
.rfpd-runtop svg{color:${T.primary};flex:none;}
.rfpd-runlabel{font-size:13px;font-weight:600;color:${T.text};
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.rfpd-clock{margin-left:auto;font-size:13px;font-weight:650;color:${T.primary};
  font-variant-numeric:tabular-nums;letter-spacing:.01em;}
.rfpd-bar{height:4px;border-radius:999px;background:#F1F5F9;overflow:hidden;margin:11px 0 8px;}
.rfpd-barfill{height:100%;border-radius:999px;
  background:linear-gradient(90deg,${T.primary},#60A5FA);transition:width .12s linear;}
.rfpd-runmeta{font-size:11.5px;color:${T.muted};font-variant-numeric:tabular-nums;}

/* results */
.rfpd-results{margin-top:30px;}
.rfpd-rhead{display:flex;align-items:center;gap:10px;margin-bottom:12px;padding:0 3px;}
.rfpd-rtitle{font-size:15px;font-weight:650;letter-spacing:-.01em;}
.rfpd-rmeta{font-size:12.5px;color:${T.muted};}
.rfpd-sort{margin-left:auto;display:flex;gap:3px;}
.rfpd-pager{display:flex;align-items:center;flex-wrap:wrap;gap:12px 20px;padding:12px 16px;
  border-top:1px solid ${T.border};font-size:13px;color:${T.muted};}
.rfpd-pager label{display:flex;align-items:center;gap:8px;margin-left:auto;}
.rfpd-pager select{width:auto;}
.rfpd-pager-nav{display:flex;align-items:center;gap:8px;}
.rfpd-sortbtn{border:0;background:transparent;padding:4px 9px;border-radius:999px;font-family:inherit;
  font-size:11.5px;font-weight:600;color:${T.muted};cursor:pointer;transition:.12s;}
.rfpd-sortbtn:hover{color:${T.text};}
.rfpd-sortbtn.is-on{background:#EFF6FF;color:${T.secondary};}

.rfpd-row{display:flex;gap:16px;align-items:flex-start;width:100%;padding:14px 16px;text-align:left;
  background:${T.surface};border:1px solid ${T.border};border-radius:10px;font-family:inherit;
  cursor:pointer;transition:border-color .14s,box-shadow .14s,transform .14s;}
.rfpd-row + .rfpd-row{margin-top:8px;}
.rfpd-row:hover{border-color:#CBD5E1;box-shadow:0 3px 10px rgba(15,23,42,.07);}
.rfpd-row.is-closed{background:#FCFDFE;}
.rfpd-row.is-closed .rfpd-rt{color:${T.muted};font-weight:550;}
.rfpd-row:hover .rfpd-go{opacity:1;transform:none;}
.rfpd-rmain{flex:1;min-width:0;}
.rfpd-rtop{display:flex;align-items:center;gap:8px;margin-bottom:5px;}
.rfpd-tag{display:inline-flex;align-items:center;height:18px;padding:0 7px;border-radius:4px;
  background:#EFF6FF;color:${T.secondary};font-size:10px;font-weight:700;letter-spacing:.05em;}
.rfpd-kwtag{display:inline-flex;align-items:center;height:18px;padding:0 7px;border-radius:4px;
  background:#FFFBEB;color:#B45309;font-size:10.5px;font-weight:600;max-width:170px;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.rfpd-kwcell{display:flex;flex-wrap:wrap;gap:4px;}
/* unstarred keywords the lead also mentions: outlined, quieter than the starred tags */
.rfpd-kwtag.is-also{background:transparent;color:${T.muted};box-shadow:inset 0 0 0 1px #CBD5E1;
  font-weight:500;}
.rfpd-sample{display:inline-flex;align-items:center;height:18px;padding:0 6px;border-radius:4px;
  background:#F1F5F9;color:#94A3B8;font-size:10px;font-weight:600;letter-spacing:.03em;}
.rfpd-rt{display:block;font-size:13.5px;font-weight:600;line-height:1.42;color:${T.text};}
.rfpd-rsub{display:flex;flex-wrap:wrap;align-items:center;gap:3px 14px;margin-top:6px;
  font-size:11.5px;color:${T.muted};}
.rfpd-rsub span{display:inline-flex;align-items:center;gap:5px;min-width:0;}
.rfpd-rsub svg{flex:none;opacity:.8;}

.rfpd-contact{display:flex;flex-wrap:wrap;align-items:center;gap:4px 12px;margin-top:7px;
  padding-top:7px;border-top:1px dashed ${T.border};font-size:11.5px;}
.rfpd-cname{color:${T.muted};font-weight:500;}
.rfpd-clink{display:inline-flex;align-items:center;gap:5px;color:${T.primary};
  text-decoration:none;font-weight:500;border-radius:4px;}
.rfpd-clink:hover{text-decoration:underline;}
.rfpd-clink svg{flex:none;opacity:.75;}
.rfpd-row.is-closed .rfpd-clink{color:${T.muted};}

.rfpd-rside{flex:none;display:flex;flex-direction:column;align-items:flex-end;gap:5px;
  padding-left:4px;}
.rfpd-rval{font-size:13.5px;font-weight:650;font-variant-numeric:tabular-nums;color:${T.text};}
.rfpd-rdue{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;color:${T.muted};
  white-space:nowrap;}
.rfpd-rdue.is-soon{color:${T.accent};font-weight:600;}
.rfpd-match{font-size:10.5px;font-weight:700;color:#15803D;letter-spacing:.02em;}
.rfpd-match.is-mid{color:${T.primary};}
.rfpd-match.is-low{color:${T.muted};}
.rfpd-go{flex:none;align-self:center;color:#CBD5E1;opacity:0;transform:translateX(-3px);
  transition:.16s;}

.rfpd-none{display:flex;flex-direction:column;align-items:center;gap:8px;padding:40px 20px;
  background:${T.surface};border:1px dashed ${T.border};border-radius:10px;
  color:${T.muted};font-size:13px;}

/* skeleton */
.rfpd-skrow{cursor:default;}
.rfpd-skrow:hover{border-color:${T.border};box-shadow:none;}
.rfpd-sk{background:linear-gradient(90deg,#F1F5F9 25%,#E2E8F0 37%,#F1F5F9 63%);
  background-size:400% 100%;animation:rfpd-sh 1.4s ease infinite;border-radius:5px;}
@keyframes rfpd-sh{0%{background-position:100% 50%;}100%{background-position:0 50%;}}
@media (prefers-reduced-motion:reduce){
  .rfpd-sk{animation:none;}
  .rfpd-spin{animation-duration:2s;}
}

@media (max-width:560px){
  .rfpd-root{padding:24px 14px 48px;}
  .rfpd-card{padding:20px;}
  .rfpd-foot{flex-wrap:wrap;}
  .rfpd-foot .rfpd-btn{flex:1;}
}
`;

/* ── component ────────────────────────────────────────────────────────────── */
export default function RFPDiscovery({ onSearch, onOpenRequest }) {
  /* keywords */
  const [keywords, setKeywords] = useState(seedKeywords);
  const [draft, setDraft] = useState('');
  const [kwFocus, setKwFocus] = useState(false);
  const [kwNote, setKwNote] = useState(null); // { text, warn }
  const kwInputRef = useRef(null);
  const pillListRef = useRef(null);
  const pillExitRef = useRef(null);
  const measureRef = useRef(null);
  const orderedKeywords = useMemo(() => orderKeywords(keywords), [keywords]);
  const requiredKeywords = useMemo(
    () => orderedKeywords.filter((k) => k.starred).map((k) => k.text),
    [orderedKeywords]
  );
  // unstarred pills: searched after the starred ones; also tag the leads that mention them
  const optionalKeywords = useMemo(
    () => orderedKeywords.filter((k) => !k.starred).map((k) => k.text),
    [orderedKeywords]
  );
  const alsoKey = alsoKeyOf(optionalKeywords);
  const alsoRef = useRef(optionalKeywords);
  alsoRef.current = optionalKeywords;
  const atKeywordCap = keywords.length >= MAX_KEYWORDS;
  const needsStar = keywords.length > 0 && requiredKeywords.length === 0;
  const captureFlip = useFlipList(pillListRef, pillExitRef, keywords);

  /* app-wide single-flight flag: a LinkedIn run shares the harvest Chrome profile */
  const { harvestRunning, setHarvestRunning } = useHarvestData();

  /* connections (GET /dynamic365/connections) */
  const [sourceGroups, setSourceGroups] = useState([]);
  const [selected, setSelected] = useState([]);
  // Once the user edits the selection, a late connections load must not reset it.
  const pickedRef = useRef(false);
  const pick = (updater) => {
    pickedRef.current = true;
    setSelected(updater);
  };
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);
  const selRef = useRef(null);
  const listRef = useRef(null);
  const searchRef = useRef(null);
  const allSources = useMemo(() => sourceGroups.flatMap((g) => g.items), [sourceGroups]);
  const sourceById = useMemo(() => Object.fromEntries(allSources.map((s) => [s.id, s])), [allSources]);
  /* web search locations: null until the connections load, then the server's default (UAE) */
  const [locations, setLocations] = useState(null);
  const [locDraft, setLocDraft] = useState('');

  /* results + the backend run being followed */
  const [view, setView] = useState('results'); // results (landing list) | search (new request)
  const [loadingRows, setLoadingRows] = useState(true);
  const [loadError, setLoadError] = useState(null);
  const [run, setRun] = useState(null); // GET /dynamic365/runs/{id} while status === 'running'
  const [lastRun, setLastRun] = useState(null); // the most recent finished run (report under the table)
  // What the table shows: null = every saved lead; { keywords, sources } = what a search found.
  const [scope, setScope] = useState(null);
  const [runError, setRunError] = useState(null);
  const [d365Rows, setD365Rows] = useState([]); // RFP / tender / signal rows (dynamic365)
  const [liRows, setLiRows] = useState([]); // LinkedIn post leads, mapped by feedLeadRow
  const results = useMemo(() => [...d365Rows, ...liRows], [d365Rows, liRows]);
  /* the LinkedIn post search being followed: { jobId, runId, keywords, mode, message,
     combined, progress, startedAt } while it runs; liReport = how the last one ended */
  const [liMode, setLiMode] = useState('search');
  const [liRun, setLiRun] = useState(null);
  const [liStall, setLiStall] = useState(false);
  const [liReport, setLiReport] = useState(null);
  const liStallWatch = useRef(makeStallWatch());
  const [sortBy, setSortBy] = useState('match'); // match | due
  const [pageSize, setPageSize] = useState(100); // table rows per page
  const [page, setPage] = useState(1);
  const tableRef = useRef(null);
  const [fSources, setFSources] = useState([]);
  const [fKinds, setFKinds] = useState([]);
  const [fKeywords, setFKeywords] = useState([]);
  const [fAlso, setFAlso] = useState([]); // unstarred keywords the lead also mentions
  const [fDue, setFDue] = useState('any');
  const [fContact, setFContact] = useState('any');
  const [openFacet, setOpenFacet] = useState(null);
  const [now, setNow] = useState(Date.now);
  const running = Boolean(run); // RFP crawl
  const liRunning = Boolean(liRun); // LinkedIn post search
  const busy = running || liRunning;

  // Latest values for the poll callbacks, which outlive a render.
  const runningRef = useRef(running);
  runningRef.current = running;
  const liRunningRef = useRef(liRunning);
  liRunningRef.current = liRunning;
  const liRunRef = useRef(liRun);
  liRunRef.current = liRun;
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const d365RowsRef = useRef(d365Rows);
  d365RowsRef.current = d365Rows;

  /* Every table load sends the current unstarred pills (`also`), and remembers the query
     and pill set the shown rows were tagged with, so a pill edit can re-tag them. */
  const rowsQueryRef = useRef({});
  const taggedAlsoRef = useRef('');
  const fetchRequests = useCallback((params = {}) => {
    rowsQueryRef.current = params;
    taggedAlsoRef.current = alsoKeyOf(alsoRef.current);
    return getD365Requests({ ...params, also: uniq([...(params.also || []), ...alsoRef.current]) });
  }, []);

  /** A finished run's rows replace the table's view: from the landing list (no scope)
   * the other source's saved rows are cleared unless its run is still going; an
   * existing scope just gains the run's keywords / sources. */
  const adoptScope = useCallback((found, otherRunning, clearOther) => {
    if (!scopeRef.current && !otherRunning) clearOther([]);
    setScope((prev) => (prev
      ? { keywords: uniq([...prev.keywords, ...found.keywords]), sources: uniq([...prev.sources, ...found.sources]) }
      : found));
  }, []);

  /* ---- data loading ---- */
  const loadAll = useCallback(async () => {
    setLoadingRows(true);
    setLoadError(null);
    try {
      const [groups, rows, runs, li, activeHarvest] = await Promise.all([
        getD365Connections(),
        fetchRequests(),
        listD365Runs().catch(() => []),
        loadLinkedin().catch(() => ({ runs: [], rows: [] })),
        getActiveRun().catch(() => null),
      ]);
      setSourceGroups([...groups, LI_GROUP]);
      const webSource = groups.flatMap((g) => g.items).find((s) => s.id === WEB_ID);
      setLocations((prev) => prev ?? (webSource?.default_locations || []));
      setD365Rows(rows);
      setLiRows(li.rows);
      if (!pickedRef.current) {
        // only sites with a keyword search can be part of a search run; LinkedIn is
        // opt-in (it holds the shared harvest browser for minutes)
        setSelected(groups.flatMap((g) => g.items).filter((s) => s.searchable).map((s) => s.id));
      }
      // Re-attach to a search still running on the server (page reload, another tab).
      const active = runs.find((r) => r.status === 'running');
      if (active) setRun(active);
      const liActive = activeHarvest?.active && activeHarvest.job_id
        && li.runs.find((r) => r.run_id === activeHarvest.run_id);
      if (liActive) {
        setLiRun((prev) => prev || {
          jobId: activeHarvest.job_id,
          runId: liActive.run_id,
          keywords: liActive.queries || [],
          mode: liActive.mode,
          message: 'Following the LinkedIn search…',
          combined: liActive.total_found || 0,
          progress: 0,
          startedAt: Date.parse(liActive.executed_at) || Date.now(),
        });
      }
    } catch (err) {
      setLoadError(err.message || 'Could not load RFP Discovery data.');
    } finally {
      setLoadingRows(false);
    }
  }, [fetchRequests]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  /* back from a search's results to every saved lead */
  const showAll = async () => {
    setScope(null);
    clearFilters();
    setLoadingRows(true);
    try {
      const [rows, li] = await Promise.all([
        fetchRequests(),
        loadLinkedin().catch(() => ({ rows: [] })),
      ]);
      setD365Rows(rows);
      setLiRows(li.rows);
    } catch (err) {
      setLoadError(err.message || 'Could not load RFP Discovery data.');
    } finally {
      setLoadingRows(false);
    }
  };

  /* ---- follow a run: poll until it finishes, then pull the rows it saved ---- */
  const runId = run?.id;
  useEffect(() => {
    if (!runId) return undefined;
    let cancelled = false;
    let timer = null;
    const poll = async () => {
      let r;
      try {
        r = await getD365Run(runId);
      } catch (err) {
        if (cancelled) return;
        if (err.status === 404) {
          // runs live in the API's memory, so a restart forgets them (and stops the crawl)
          setRunError('The search was interrupted because the API restarted. Run it again.');
          setRun(null);
          return;
        }
        timer = setTimeout(poll, POLL_MS * 2); // transient error: keep following
        return;
      }
      if (cancelled) return;
      if (r.status === 'running') {
        setRun(r);
        timer = setTimeout(poll, POLL_MS);
        return;
      }
      try {
        // the leads this search found on those sites (server-side: rows tagged with the
        // keywords whose site search returned them), not a text filter over saved leads
        const found = r.keywords.length ? { keywords: r.keywords, sources: r.sources } : null;
        const rows = await fetchRequests(found ? { ...found, also: r.optional_keywords || [] } : {});
        if (cancelled) return;
        if (found) adoptScope(found, liRunningRef.current, setLiRows);
        setD365Rows(rows);
      } catch (err) {
        if (!cancelled) setRunError(err.message || 'Could not load the search results.');
      }
      if (cancelled) return;
      if (r.status === 'failed') setRunError(`The search failed: ${r.error || 'unknown error'}`);
      setLastRun(r);
      setRun(null);
    };
    timer = setTimeout(poll, POLL_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [runId, adoptScope, fetchRequests]);

  /* A pill starred / unstarred / added / removed: re-tag the rows on screen with the new
     unstarred set. Same query as the rows came from; only `alsoKeywords` changes, so the
     rows themselves (and a search's scope) stay exactly as they were. */
  useEffect(() => {
    if (busy || loadingRows || alsoKey === taggedAlsoRef.current || !d365RowsRef.current.length) {
      return undefined;
    }
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        const fresh = await fetchRequests(rowsQueryRef.current);
        if (cancelled || runningRef.current) return;
        const tags = new Map(fresh.map((r) => [r.id, { tags: r.tags, alsoKeywords: r.alsoKeywords || [] }]));
        setD365Rows((prev) => prev.map((r) => (tags.has(r.id) ? { ...r, ...tags.get(r.id) } : r)));
      } catch {
        taggedAlsoRef.current = ''; // retry on the next pill change; the rows stay as shown
      }
    }, 400);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [alsoKey, busy, loadingRows, fetchRequests]);

  /* ---- follow a LinkedIn post search (GET /harvest-status, the Source Runs poll) until
     it ends, then show the leads it saved ---- */
  const liJobId = liRun?.jobId;
  useEffect(() => {
    if (!liJobId) return undefined;
    let cancelled = false;
    liStallWatch.current.reset();

    const finish = async (st, failMsg) => {
      setLiStall(false);
      setHarvestRunning(false);
      if (failMsg) setRunError((prev) => joinMsg(prev, failMsg));
      const runIdNow = st?.run_id || liRunRef.current?.runId;
      let found = null;
      if (runIdNow) {
        try {
          const res = await getLinkedinFeedResult(runIdNow);
          const queries = res.queries || [];
          found = { queries, rows: (res.jobs || []).map((j) => feedLeadRow(j, queries, res.mode)) };
        } catch { /* no saved run row — only the report below */ }
      }
      if (cancelled) return;
      if (found) {
        adoptScope({ keywords: found.queries, sources: [LI_ID] }, runningRef.current, setD365Rows);
        setLiRows(found.rows);
      }
      const t0 = liRunRef.current?.startedAt;
      setLiReport({
        status: st?.status || 'failed',
        message: st?.message || '',
        leads: found ? found.rows.length : 0,
        ms: t0 ? Date.now() - t0 : 0,
      });
      setLiRun(null);
    };

    const cancel = pollHarvestJob(liJobId, {
      stallWatch: liStallWatch.current,
      onProgress: (st, stalled) => {
        if (cancelled) return;
        setLiRun((r) => r && {
          ...r,
          message: st.message || r.message,
          combined: st.combined ?? r.combined,
          progress: st.progress ?? r.progress,
        });
        setLiStall(stalled);
      },
      onDone: (st) => {
        let msg = null;
        if (st.status === 'action_required') {
          msg = 'LinkedIn is not signed in — connect LinkedIn (Rule Engine), then run the search again.';
        } else if (st.status === 'failed') {
          msg = `The LinkedIn search failed: ${st.error || st.message || 'unknown error'}`;
        }
        finish(st, msg);
      },
      onError: (err) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          // the API restarted: the detached run died with it
          finish(null, 'The LinkedIn search was interrupted because the API restarted. Run it again.');
          return;
        }
        // The run may still be going — stop following but keep the harvest lock.
        setRunError((prev) => joinMsg(prev, 'Lost contact with the backend while following the LinkedIn search. Reload the page to follow it again.'));
        setLiStall(false);
        setLiRun(null);
      },
    });
    return () => {
      cancelled = true;
      cancel();
    };
  }, [liJobId, adoptScope, setHarvestRunning]);

  /* run clocks: the RFP crawl from the server's start time (a re-attached run shows
     its real age), the LinkedIn search from its start */
  useEffect(() => {
    if (!busy) return undefined;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 200);
    return () => clearInterval(id);
  }, [busy]);
  const elapsed = run?.started_at ? Math.max(0, now - Date.parse(run.started_at)) : 0;
  const liElapsed = liRun?.startedAt ? Math.max(0, now - liRun.startedAt) : 0;

  /* ---- keyword helpers ---- */
  // Typed keywords are added unstarred; the user stars the main ones. Each one
  // morphs out of the input from the spot where its text was typed.
  const addKeywords = (raw) => {
    const src = String(raw);
    const parts = [];
    src.split(/[,\n;\t]/).reduce((pos, part) => {
      const lead = part.length - part.trimStart().length;
      const text = part.trim().replace(/\s+/g, ' ');
      if (text) parts.push({ text, start: pos + lead });
      return pos + part.length + 1;
    }, 0);
    if (!parts.length) return;

    const input = kwInputRef.current;
    const ir = input?.getBoundingClientRect();
    const cs = input ? getComputedStyle(input) : null;
    if (!measureRef.current) measureRef.current = document.createElement('canvas').getContext('2d');
    const ctx = measureRef.current;
    if (ctx && cs) ctx.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;

    let next = keywords;
    const enter = {};
    const pop = [];
    let added = 0;
    let dupes = 0;
    let capped = false;
    for (const p of parts) {
      const hit = next.find((k) => k.text.toLowerCase() === p.text.toLowerCase());
      if (hit) {
        dupes += 1;
        pop.push(hit.id); // point at the pill that is already there
        continue;
      }
      if (next.length >= MAX_KEYWORDS) {
        capped = true;
        break;
      }
      const kw = newKeyword(p.text);
      next = [...next, kw];
      if (ir && cs) {
        const x = ctx ? ctx.measureText(src.slice(0, p.start)).width - (input.scrollLeft || 0) : 0;
        enter[kw.id] = {
          left: ir.left + Math.max(0, Math.min(x, ir.width - 24)),
          top: ir.top,
          height: ir.height,
          fontPx: parseFloat(cs.fontSize) || 13.5,
          delay: added * 70,
        };
      }
      added += 1;
    }

    captureFlip({ enter, pop });
    setKeywords(next === keywords ? [...next] : next);
    setDraft('');
    if (capped) {
      setKwNote({ text: `You can add up to ${MAX_KEYWORDS} keywords per search.`, warn: true });
    } else if (dupes && !added) {
      setKwNote({ text: 'That keyword is already in the list. Click its star to search it first.' });
    } else if (added && !next.some((k) => k.starred)) {
      setKwNote({ text: 'Click the star on your main keyword. Starred keywords are searched first.' });
    } else {
      setKwNote(null);
    }
  };

  const removeKeyword = (id) => {
    captureFlip();
    setKeywords((prev) => prev.filter((k) => k.id !== id));
    setKwNote(null);
  };

  const toggleStar = (id) => {
    const kw = keywords.find((k) => k.id === id);
    if (!kw) return;
    captureFlip({ pop: kw.starred ? [] : [id] });
    setKeywords((prev) => prev.map((k) => (k.id === id ? { ...k, starred: !k.starred } : k)));
    setKwNote(
      kw.starred
        ? { text: `“${kw.text}” is unstarred: it is searched after your starred keywords.` }
        : { text: `“${kw.text}” is starred: it is searched first.` }
    );
  };

  const onKwKeyDown = (e) => {
    if (e.key === 'Enter' || e.key === ',' || e.key === 'Tab') {
      if (!draft.trim()) {
        if (e.key !== 'Tab') e.preventDefault();
        return;
      }
      e.preventDefault();
      addKeywords(draft);
    }
  };

  const onKwPaste = (e) => {
    const text = e.clipboardData.getData('text');
    if (!/[,\n;\t]/.test(text)) return;
    e.preventDefault();
    addKeywords(text);
  };

  /* ---- connection helpers ---- */
  const filteredGroups = useMemo(() => {
    const q = query.trim().toLowerCase();
    return sourceGroups.map((g) => {
      // Match the region/category only, not the "Government ·" prefix, so that
      // searching "gov" hits GovTribe and sam.gov rather than every gov group.
      const groupScope = g.group.split('·').pop().trim().toLowerCase();
      return {
        group: g.group,
        items: q
          ? g.items.filter(
              (s) =>
                s.name.toLowerCase().includes(q) ||
                s.domain.toLowerCase().includes(q) ||
                groupScope.includes(q)
            )
          : g.items,
      };
    }).filter((g) => g.items.length);
  }, [query, sourceGroups]);

  const flatItems = useMemo(() => filteredGroups.flatMap((g) => g.items), [filteredGroups]);

  useEffect(() => setActiveIdx(0), [query]);

  // A keyword search runs each site's own search, so sites without one can't be picked.
  const toggleSource = (id) => {
    if (!sourceById[id]?.searchable) return;
    pick((prev) => (prev.includes(id) ? prev.filter((s) => s !== id) : [...prev, id]));
  };

  const toggleGroup = (items) => {
    const ids = items.filter((i) => i.searchable).map((i) => i.id);
    if (!ids.length) return;
    const allOn = ids.every((id) => selected.includes(id));
    pick((prev) =>
      allOn ? prev.filter((id) => !ids.includes(id)) : [...new Set([...prev, ...ids])]
    );
  };

  /* close on outside click / Escape */
  useEffect(() => {
    if (!open) return;
    const onDown = (e) => {
      if (selRef.current && !selRef.current.contains(e.target)) setOpen(false);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  useEffect(() => {
    if (open && searchRef.current) searchRef.current.focus();
  }, [open]);

  const onPanelKeyDown = (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!flatItems.length) return;
      const dir = e.key === 'ArrowDown' ? 1 : -1;
      const next = (activeIdx + dir + flatItems.length) % flatItems.length;
      setActiveIdx(next);
      const node = listRef.current?.querySelector(`[data-idx="${next}"]`);
      if (node) node.scrollIntoView({ block: 'nearest' });
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const item = flatItems[activeIdx];
      if (item) toggleSource(item.id);
    }
  };

  /* ---- actions ---- */
  const unsearchable = allSources.filter((s) => !s.searchable).length;
  const liPicked = selected.includes(LI_ID);
  const d365Sources = selected.filter((id) => id !== LI_ID);
  // web search: picked locations, the choices offered, and how many of its searches will run
  const webSource = sourceById[WEB_ID];
  const webPicked = selected.includes(WEB_ID);
  const pickedLocations = locations || [];
  const locationChoices = uniq([...(webSource?.locations || []), ...pickedLocations]);
  // unstarred keywords each source searches (server limits from GET /connections)
  const unstarredFor = (src) => Math.min(optionalKeywords.length, src?.max_unstarred_searches ?? 0);
  const rfpSite = d365Sources.map((id) => sourceById[id]).find((s) => s && !RUN_CHANNEL_IDS.includes(s.id));
  const siteUnstarred = unstarredFor(rfpSite);
  const samUnstarred = selected.includes(SAM_ID) ? unstarredFor(sourceById[SAM_ID]) : 0;
  const liQueries = linkedinQueries(requiredKeywords, optionalKeywords);
  const webPossible = (webSource?.phrasings || 0) * Math.max(pickedLocations.length, 1)
    * (Math.max(requiredKeywords.length, 1) + unstarredFor(webSource));
  const webWillRun = Math.min(webPossible, webSource?.max_searches ?? webPossible);
  const toggleLocation = (loc) => setLocations((prev) => {
    const cur = prev || [];
    return cur.includes(loc) ? cur.filter((l) => l !== loc) : [...cur, loc];
  });
  const addLocation = (text) => {
    const loc = text.trim().replace(/\s+/g, ' ');
    setLocDraft('');
    if (!loc) return;
    setLocations((prev) => {
      const cur = prev || [];
      return cur.some((l) => l.toLowerCase() === loc.toLowerCase()) ? cur : [...cur, loc];
    });
  };
  // LinkedIn drives the shared harvest browser: one harvest at a time, app-wide
  const liBlocked = liPicked && harvestRunning && !liRunning;
  const ready = requiredKeywords.length > 0 && selected.length > 0 && !liBlocked;
  const keywordsAtDefault = keywords.length === 0;
  // the one footer hint that explains a disabled Run search (most specific first)
  let footWarn = null;
  if (liBlocked) {
    footWarn = { text: 'LinkedIn is busy: another harvest is running', title: 'LinkedIn posts share the harvest browser with the Rule Engine and Source Runs. Wait for that harvest to finish, or unselect LinkedIn posts.' };
  } else if (needsStar) {
    footWarn = { text: 'Star at least one keyword to search', title: 'Starred keywords are searched first; at least one is needed. Unstarred keywords are searched after them.' };
  } else if (unsearchable > 0) {
    footWarn = { text: `${unsearchable} source${unsearchable > 1 ? 's have' : ' has'} no keyword search`, title: "These sources are bot-protected or single fixed pages, so they can't be searched by keyword." };
  }

  const reset = () => {
    captureFlip();
    setKeywords(seedKeywords());
    setKwNote(null);
    setDraft('');
    pick([]);
    setQuery('');
    setLocations(webSource?.default_locations || []);
    setLocDraft('');
  };

  /** RFP crawl over the picked dynamic365 channels. */
  const startRfpCrawl = async (payload) => {
    try {
      setRun(await startD365Run(payload));
    } catch (err) {
      // 409: one crawl at a time (one headless browser) — follow the one already going
      const other = err.status === 409 ? err.body?.detail?.run : null;
      if (other) {
        setRun(other);
        setRunError((prev) => joinMsg(prev, 'Another RFP search was already running, so its progress is shown instead. Run yours when it finishes.'));
      } else {
        setRunError((prev) => joinMsg(prev, err.message || 'Could not start the search.'));
      }
    }
  };

  /** LinkedIn post search for the keywords — the Source Runs "LinkedIn Feed" run. */
  const startLinkedinSearch = async (kws) => {
    setHarvestRunning(true);
    setLiStall(false);
    try {
      const res = await runLinkedinFeedAgent(liMode, kws);
      setLiRun({
        jobId: res.job_id,
        runId: res.run_id,
        keywords: res.queries?.length ? res.queries : kws,
        mode: res.mode,
        message: 'Opening LinkedIn…',
        combined: 0,
        progress: 0,
        startedAt: Date.now(),
      });
    } catch (err) {
      // 409 = a harvest is already running elsewhere — keep the app-wide lock on
      const conflict = err instanceof ApiError && err.status === 409;
      setHarvestRunning(conflict);
      setRunError((prev) => joinMsg(prev, conflict
        ? 'LinkedIn was not searched: another harvest is already running (Rule Engine or Source Runs). Run it again when that one finishes.'
        : `LinkedIn was not searched: ${err.message || 'could not reach the harvest backend.'}`));
    }
  };

  const runSearch = async () => {
    if (!ready || busy) return;
    // starred keywords are searched first, then the unstarred ones, one search each
    const kws = requiredKeywords;
    const optional = optionalKeywords;

    // hand off to the host router when one is wired up, otherwise run it here
    if (onSearch) {
      const handled = onSearch({
        keywords: kws, optionalKeywords: optional, sources: selected, linkedinMode: liPicked ? liMode : null,
        locations: webPicked ? pickedLocations : undefined,
      });
      if (handled === true) return;
    }

    clearFilters();
    setOpen(false);
    setRunError(null);
    setView('results');
    // the table now shows what this search finds, as each part finishes
    setScope({ keywords: kws, sources: selected });
    setD365Rows([]);
    setLiRows([]);
    setLastRun(null);
    setLiReport(null);
    await Promise.all([
      d365Sources.length
        ? startRfpCrawl({
          keywords: kws, optionalKeywords: optional, sources: d365Sources,
          ...(webPicked ? { locations: pickedLocations } : {}),
        })
        : null,
      liPicked ? startLinkedinSearch(linkedinQueries(kws, optional)) : null,
    ]);
  };

  /* "Add" opens the request form (Run search stays disabled while a run is going) */
  const openNewRequest = () => setView('search');
  // The backend has no cancel: the crawl finishes on the server and saves its rows;
  // this only stops following it (reloading the page re-attaches).
  const stopWatching = () => setRun(null);
  const openSource = (row) => {
    if (row.sourceUrl) openInNewTab(row.sourceUrl);
  };

  /* Escape closes the New request popup (the sources dropdown takes Escape first) */
  useEffect(() => {
    if (view !== 'search' || open) return undefined;
    const onKey = (e) => { if (e.key === 'Escape') setView('results'); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [view, open]);

  /* facets are built from what actually came back, so the menus never offer a
     source or type that would return nothing */
  const facets = useMemo(
    () => ({
      sources: facet(results, 'sourceName'),
      kinds: facet(results, 'type'),
      keywords: facetMany(results, rowKeywords),
      also: facetMany(results, rowAlso),
    }),
    [results]
  );

  const filtered = useMemo(
    () =>
      results.filter(
        (r) =>
          (!fSources.length || fSources.includes(r.sourceName)) &&
          (!fKinds.length || fKinds.includes(r.type)) &&
          (!fKeywords.length || rowKeywords(r).some((k) => fKeywords.includes(k))) &&
          (!fAlso.length || rowAlso(r).some((k) => fAlso.includes(k))) &&
          passesDeadline(r, fDue) &&
          passesContact(r, fContact)
      ),
    [results, fSources, fKinds, fKeywords, fAlso, fDue, fContact]
  );

  // a filter on a keyword that is no longer unstarred (starred or removed) would hide every row
  useEffect(() => {
    setFAlso((prev) => {
      const next = prev.filter((k) => facets.also.some((o) => o.value === k));
      return next.length === prev.length ? prev : next;
    });
  }, [facets.also]);

  const sorted = useMemo(() => {
    const rows = [...filtered];
    // still-open notices always rank above expired ones, whichever sort is on
    if (sortBy !== 'due') {
      return rows.sort((a, b) => openRank(a) - openRank(b) || b.match - a.match);
    }
    return rows.sort((a, b) => {
      const r = openRank(a) - openRank(b);
      if (r !== 0) return r;
      const da = daysUntil(a.due);
      const db = daysUntil(b.due);
      if (da === null || db === null) return b.match - a.match;
      return da - db;
    });
  }, [filtered, sortBy]);

  // one page of the filtered, sorted rows; a new filter, sort, search or page size starts at page 1
  useEffect(() => {
    setPage(1);
  }, [fSources, fKinds, fKeywords, fAlso, fDue, fContact, sortBy, pageSize, scope]);
  const totalPages = Math.max(1, Math.ceil(sorted.length / pageSize));
  const currentPage = Math.min(page, totalPages);
  const pageStart = (currentPage - 1) * pageSize;
  const pageRows = sorted.slice(pageStart, pageStart + pageSize);
  const goToPage = (n) => {
    setPage(n);
    if (tableRef.current) tableRef.current.scrollTop = 0; // the table scrolls inside its card
  };

  const filterCount =
    fSources.length +
    fKinds.length +
    fKeywords.length +
    fAlso.length +
    (fDue !== 'any' ? 1 : 0) +
    (fContact !== 'any' ? 1 : 0);

  const clearFilters = () => {
    setFSources([]);
    setFKinds([]);
    setFKeywords([]);
    setFAlso([]);
    setFDue('any');
    setFContact('any');
    setOpenFacet(null);
  };
  const flip = (setter) => (value) =>
    setter((prev) => (prev.includes(value) ? prev.filter((v) => v !== value) : [...prev, value]));

  /* run progress — real per-page progress from GET /dynamic365/runs/{id} */
  const runTotal = run?.total || 0;
  const runDone = run?.done || 0;
  // a sliver while pages are still being fetched (done stays 0 until extraction starts)
  const pct = running ? Math.min(99, Math.max(3, runTotal ? (runDone / runTotal) * 100 : 0)) : 100;
  const scanningName = run?.current;
  const runChannels = run?.sources?.length || 0;
  const report = lastRun?.report;
  const samLimit = scope ? samLimitNotice(report?.sam) : null;
  // nothing but SAM.gov was searched, so an empty table is the limit's doing, not "no results"
  const samLimitOnly = Boolean(samLimit) && scope.sources.every((id) => id === SAM_ID);

  /* ── requests list (landing page) ─────────────────────────────────────── */
  const listPage = (() => {
    const allOpen = results.filter((r) => openRank(r) === 0).length;
    const closingSoon = results.filter((r) => openRank(r) === 0 && daysUntil(r.due) <= 7).length;
    const withContact = results.filter((r) => r.email || r.phone).length;
    const COLS = 8;
    return (
      <>
        <style>{CSS}</style>
        <div className="ha-pagehead">
          <div className="ha-pagehead-titles">
            <h1>RFP Discovery</h1>
            <p className="ha-sub">
              {running
                ? `Running search across ${runChannels} connection${runChannels === 1 ? '' : 's'}${liRunning ? ' and LinkedIn' : ''}…`
                : liRunning
                  ? 'Searching LinkedIn posts…'
                  : `${results.length} business request${results.length === 1 ? '' : 's'} · ${allOpen} still open`}
            </p>
          </div>
          <div className="ha-pagehead-actions">
            {liRunning && (
              // stops the LinkedIn run (the app's one harvest); it saves what it found
              <StopHarvestButton harvestRunning={harvestRunning}
                onStopped={() => setLiRun((r) => r && { ...r, message: 'Stop requested — saving the leads found so far…' })} />
            )}
            {running && (
              <button type="button" className="ha-btn ha-btn-secondary" onClick={stopWatching}
                title="The search keeps running on the server and saves its results; reload the page to follow it again."
                style={{ height: 34, padding: '0 14px' }}>
                <X size={14} /> Stop watching
              </button>
            )}
            <button type="button" className="ha-btn ha-btn-primary" onClick={openNewRequest}
              style={{ height: 34, padding: '0 14px' }}>
              <Plus size={15} /> Add
            </button>
          </div>
        </div>

        <div className="ha-pagebody">
          <div className="ha-runstats">
            {[
              { key: 'total', value: results.length, label: 'Business requests', color: T.primary },
              { key: 'open', value: allOpen, label: 'Still open', color: '#047857' },
              { key: 'soon', value: closingSoon, label: 'Closing in 7 days', color: '#B45309' },
              { key: 'contact', value: withContact, label: 'With contact', color: T.text },
            ].map((c) => (
              <div key={c.key} className="ha-runstat">
                <b style={{ color: c.color }}>{c.value}</b><span>{c.label}</span>
              </div>
            ))}
          </div>

          {running && (
            <div className="rfpd-run" style={{ marginBottom: 0 }}>
              <div className="rfpd-runtop">
                <Loader2 className="rfpd-spin" size={15} strokeWidth={2.4} />
                <span className="rfpd-runlabel">
                  {scanningName ? `Scanning ${scanningName}…` : 'Starting run…'}
                </span>
                <span className="rfpd-clock">{fmtSecs(elapsed)}</span>
              </div>
              <div className="rfpd-bar"><div className="rfpd-barfill" style={{ width: `${pct}%` }} /></div>
              <div className="rfpd-runmeta">
                {runTotal
                  ? `${runDone} of ${runTotal} result pages read`
                  : 'Searching the sites…'}{' '}
                · {(run.keywords || []).join(', ') || 'no keywords'}
              </div>
            </div>
          )}

          {liRunning && (
            <div className="rfpd-run" style={{ marginBottom: 0 }}>
              <div className="rfpd-runtop">
                <Loader2 className="rfpd-spin" size={15} strokeWidth={2.4} />
                <span className="rfpd-runlabel">LinkedIn · {liRun.message || 'Starting…'}</span>
                <span className="rfpd-clock">{fmtClock(liElapsed)}</span>
              </div>
              <div className="rfpd-bar">
                <div className="rfpd-barfill" style={{ width: `${Math.min(95, Math.max(4, liRun.progress || 0))}%` }} />
              </div>
              <div className="rfpd-runmeta">
                {liRun.combined || 0} lead{liRun.combined === 1 ? '' : 's'} saved so far
                · {(liRun.keywords || []).join(', ') || 'configured search phrases'}
                · {(FEED_MODES.find((m) => m.value === liRun.mode) || {}).label || 'LinkedIn'}
              </div>
              {liStall && (
                <div className="rfpd-runmeta" style={{ color: '#B45309', display: 'flex', alignItems: 'center', gap: 6 }}>
                  <AlertCircle size={13} strokeWidth={2.2} /> {STALL_WARN_MSG}
                </div>
              )}
            </div>
          )}

          {loadError && (
            <div className="rfpd-alert">
              <AlertCircle size={15} strokeWidth={2.2} />
              <span>Could not load RFP Discovery data: {loadError}</span>
              <button type="button" className="rfpd-fclear" onClick={loadAll}>Retry</button>
            </div>
          )}
          {samLimit && (
            <div className="rfpd-alert" role="alert">
              <AlertCircle size={15} strokeWidth={2.2} />
              <span><b>SAM.gov daily limit reached.</b> {samLimit}</span>
            </div>
          )}
          {scope && !busy && (
            <div className="rfpd-scope">
              <Search size={14} strokeWidth={2.4} />
              <span>
                {results.length} result{results.length === 1 ? '' : 's'} found by searching{' '}
                {scope.sources.map((id) => sourceById[id]?.name || id).join(', ')} for{' '}
                {scope.keywords.map((k) => `“${k}”`).join(', ')}
                {facets.also.length > 0 && (
                  <> · also mention {facets.also.map((o) => `“${o.value}” (${o.count})`).join(', ')}</>
                )}
              </span>
              <button type="button" className="rfpd-fclear" onClick={showAll}>Show all saved leads</button>
            </div>
          )}
          {runError && (
            <div className="rfpd-alert">
              <AlertCircle size={15} strokeWidth={2.2} />
              <span>{runError}</span>
              <button type="button" className="rfpd-fclear" onClick={() => setRunError(null)}>Dismiss</button>
            </div>
          )}

          <div className="ha-card" style={{ overflow: 'visible' }}>
            {results.length > 0 && (
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', padding: '12px 16px', borderBottom: `1px solid ${T.border}` }}>
                <div className="rfpd-filters" style={{ margin: 0, padding: 0 }}>
                  <Facet id="src" label="Source" options={facets.sources} selected={fSources}
                    openId={openFacet} setOpenId={setOpenFacet} onPick={flip(setFSources)} />
                  <Facet id="due" label="Deadline" options={DEADLINE_OPTIONS} selected={fDue}
                    openId={openFacet} setOpenId={setOpenFacet} onPick={setFDue} single />
                  <Facet id="contact" label="Contact" options={CONTACT_OPTIONS} selected={fContact}
                    openId={openFacet} setOpenId={setOpenFacet} onPick={setFContact} single />
                  <Facet id="kind" label="Type" options={facets.kinds} selected={fKinds}
                    openId={openFacet} setOpenId={setOpenFacet} onPick={flip(setFKinds)} />
                  {facets.keywords.length > 1 && (
                    <Facet id="kw" label="Keyword" options={facets.keywords} selected={fKeywords}
                      openId={openFacet} setOpenId={setOpenFacet} onPick={flip(setFKeywords)} />
                  )}
                  <Facet id="also" label="Also mentions" options={facets.also} selected={fAlso}
                    openId={openFacet} setOpenId={setOpenFacet} onPick={flip(setFAlso)} />
                  {filterCount > 0 && (
                    <button type="button" className="rfpd-fclear" onClick={clearFilters}>Clear filters</button>
                  )}
                </div>
                <div className="rfpd-sort">
                  <button type="button" className={`rfpd-sortbtn${sortBy === 'match' ? ' is-on' : ''}`}
                    onClick={() => setSortBy('match')}>Best match</button>
                  <button type="button" className={`rfpd-sortbtn${sortBy === 'due' ? ' is-on' : ''}`}
                    onClick={() => setSortBy('due')}>Closing soonest</button>
                </div>
              </div>
            )}
            <div className="ha-table-scroll" ref={tableRef}>
              <table className="ha-table" style={{ minWidth: 1180 }}>
                <thead className="ha-thead">
                  <tr>
                    <th className="ha-th" style={{ width: '25%' }}>Request</th>
                    <th className="ha-th" style={{ width: '15%' }}>Buyer</th>
                    <th className="ha-th" style={{ width: '9%' }}>Source</th>
                    <th className="ha-th" style={{ width: '12%' }}>Keyword</th>
                    <th className="ha-th" style={{ width: '7%' }}>Value</th>
                    <th className="ha-th" style={{ width: '11%' }}>Deadline</th>
                    <th className="ha-th" style={{ width: '6%' }}>Match</th>
                    <th className="ha-th" style={{ width: '15%' }}>Contact</th>
                  </tr>
                </thead>
                <tbody>
                  {(busy || loadingRows) && [0, 1, 2].map((i) => <SkeletonTr key={i} cols={COLS} />)}
                  {!busy && !loadingRows && sorted.length === 0 && (
                    <tr><td className="ha-td" colSpan={COLS} style={{ textAlign: 'center', padding: '56px 16px', color: T.muted }}>
                      <Inbox size={30} color={T.primary} style={{ opacity: 0.5 }} />
                      <div style={{ margin: '10px 0 4px', fontWeight: 600, color: T.text, fontSize: 15 }}>
                        {filterCount
                          ? 'No requests match these filters'
                          : samLimitOnly ? 'SAM.gov daily limit reached'
                            : scope ? 'The search found nothing' : 'No business requests yet'}
                      </div>
                      {filterCount
                        ? <button type="button" className="rfpd-fclear" onClick={clearFilters}>Clear filters</button>
                        : scope
                          ? <div style={{ fontSize: 13 }}>
                              {samLimitOnly ? samLimit : 'No results on these sites for these keywords (see the run details below).'}{' '}
                              <button type="button" className="rfpd-fclear" onClick={showAll}>Show all saved leads</button>
                            </div>
                          : <div style={{ fontSize: 13 }}>Click Add to search RFP sources and LinkedIn posts by keyword.</div>}
                    </td></tr>
                  )}
                  {pageRows.map((row) => (
                    // No detail page yet: a row opens the notice / article it came from.
                    <RequestTr key={row.id} row={row} onOpen={onOpenRequest || openSource} />
                  ))}
                </tbody>
              </table>
            </div>
            {!loadingRows && sorted.length > 0 && (
              <div className="rfpd-pager">
                <span>
                  Showing {pageStart + 1}–{pageStart + pageRows.length} of {sorted.length}
                </span>
                <label>
                  Rows per page
                  <select className="ha-input ha-select" value={pageSize}
                    onChange={(e) => setPageSize(Number(e.target.value))}>
                    {PAGE_SIZE_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                  </select>
                </label>
                <div className="rfpd-pager-nav">
                  <button type="button" className="ha-btn ha-btn-secondary" disabled={currentPage <= 1}
                    onClick={() => goToPage(currentPage - 1)}>Prev</button>
                  <span>Page {currentPage} of {totalPages}</span>
                  <button type="button" className="ha-btn ha-btn-secondary" disabled={currentPage >= totalPages}
                    onClick={() => goToPage(currentPage + 1)}>Next</button>
                </div>
              </div>
            )}
          </div>
          {!running && report && (
            <div style={{ fontSize: 12, color: T.muted }}>
              Last search read {report.succeeded} of {report.sources} page{report.sources === 1 ? '' : 's'} and
              saved {report.rows} row{report.rows === 1 ? '' : 's'}
              {lastRun.finished_at && lastRun.started_at
                ? ` in ${fmtSecs(Date.parse(lastRun.finished_at) - Date.parse(lastRun.started_at))}`
                : ''}.
              {report.by_keyword && Object.keys(report.by_keyword).length > 0 && (
                <div style={{ marginTop: 2 }}>
                  {Object.entries(report.by_keyword)
                    .map(([kw, counts]) => {
                      const parts = Object.entries(counts).map(([type, n]) => `${n} ${type.toLowerCase()}${n === 1 ? '' : 's'}`);
                      return `“${kw}”: ${parts.length ? parts.join(', ') : '0 found'}`;
                    })
                    .join(' · ')}
                </div>
              )}
              {report.web && (
                <div style={{ marginTop: 2 }}>
                  Web search: {report.web.run} of {report.web.planned} search{report.web.planned === 1 ? '' : 'es'}
                  {report.web.skipped_by_cap > 0 ? ` (capped at ${report.web.cap})` : ''}
                  {report.web.locations?.length ? ` · ${report.web.locations.join(', ')}` : ' · no location'}
                  {' '}· {report.web.unique} distinct result{report.web.unique === 1 ? '' : 's'}:{' '}
                  {WEB_LEAD_TYPES.map(([key, label]) => {
                    const n = report.web.kept?.[key] || 0;
                    return `${n} ${label}${n === 1 ? '' : 's'}`;
                  }).join(', ')}
                  {report.web.official_links ? `, ${report.web.official_links} official tender link${report.web.official_links === 1 ? '' : 's'}` : ''}
                </div>
              )}
              {report.sam && (
                <div style={{ marginTop: 2 }}>
                  SAM.gov: {report.sam.calls} of {report.sam.budget} API call{report.sam.budget === 1 ? '' : 's'} used
                  {' '}({report.sam.title_searches} title search{report.sam.title_searches === 1 ? '' : 'es'},
                  {' '}{report.sam.naics_pulls} NAICS pull{report.sam.naics_pulls === 1 ? '' : 's'},
                  {' '}{report.sam.descriptions_read} description{report.sam.descriptions_read === 1 ? '' : 's'} read)
                  {' '}· {report.sam.notices_seen} notice{report.sam.notices_seen === 1 ? '' : 's'} listed,
                  {' '}{report.sam.mention} mention a keyword
                  {report.sam.not_returned > 0 && ` · ${report.sam.not_returned} more matched than SAM.gov returns in one call`}
                </div>
              )}
              {report.searches?.some((s) => !RUN_CHANNEL_IDS.includes(s.channel)) && (
                <div style={{ marginTop: 2 }}>
                  {report.searches
                    .filter((s) => !RUN_CHANNEL_IDS.includes(s.channel))
                    .map((s) => {
                      const site = `${sourceById[s.channel]?.name || s.channel} “${s.query || s.keyword}”`;
                      if (s.error) return `${site}: search failed`;
                      return `${site}: ${s.found} found`;
                    })
                    .join(' · ')}
                </div>
              )}
              {report.failures?.length > 0 && (
                <details style={{ marginTop: 4 }}>
                  <summary style={{ cursor: 'pointer' }}>
                    {report.failures.length} page{report.failures.length === 1 ? '' : 's'} could not be read
                  </summary>
                  <ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>
                    {report.failures.map((f) => (
                      <li key={`${f.url}|${f.error}`}>
                        {/^https?:/.test(f.url)
                          ? <a className="rfpd-clink" href={f.url} target="_blank" rel="noreferrer">{f.url}</a>
                          : <b>{f.url}</b>} — {f.error}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </div>
          )}
          {!liRunning && liReport && (
            <div style={{ fontSize: 12, color: T.muted }}>
              LinkedIn post search: {liReport.message || liReport.status}
              {' '}· {liReport.leads} lead{liReport.leads === 1 ? '' : 's'} shown
              {liReport.ms ? ` · ${fmtClock(liReport.ms)}` : ''}.
              {' '}All its runs are under Source Runs → LinkedIn Feed.
            </div>
          )}
        </div>
      </>
    );
  })();

  /* ── search page ──────────────────────────────────────────────────────── */
  let flatIdx = -1;

  const closeForm = () => setView('results');
  return (
    <>
      {listPage}
      {view === 'search' && (
        <div className="rfpd-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget) closeForm(); }}>
        <div className="rfpd-modal" role="dialog" aria-modal="true" aria-labelledby="rfpd-modal-title">
          <div className="rfpd-mhead">
            <div>
              <div className="rfpd-mtitle" id="rfpd-modal-title"><Plus size={16} color={T.primary} /> New request</div>
              <p className="rfpd-msub">Add keywords and pick the sources to search.</p>
            </div>
            <button type="button" className="rfpd-mclose" onClick={closeForm} aria-label="Close"><X size={18} /></button>
          </div>
          <div className="rfpd-mbody">
          {/* ── Field 1 · Keywords ───────────────────────────────────────── */}
          <section className="rfpd-field">
            <div className="rfpd-label">
              <Hash size={14} strokeWidth={2.2} />
              Keywords <span className="rfpd-req">*</span>
              <span className="rfpd-count" title="Starred keywords · keywords added">
                {requiredKeywords.length} starred · {keywords.length}/{MAX_KEYWORDS}
              </span>
            </div>
            <p className="rfpd-hint">
              Press Enter or comma to add each one. Paste a comma-separated list to add several
              at once.
            </p>

            <div
              className={`rfpd-kwbox${kwFocus ? ' is-focus' : ''}`}
              onClick={() => kwInputRef.current?.focus()}
            >
              <input
                ref={kwInputRef}
                className="rfpd-kwinput"
                value={draft}
                placeholder="e.g. Power BI, Dataverse"
                aria-label="Add a keyword"
                disabled={atKeywordCap}
                onChange={(e) => setDraft(e.target.value)}
                onKeyDown={onKwKeyDown}
                onPaste={onKwPaste}
                onFocus={() => setKwFocus(true)}
                onBlur={() => {
                  setKwFocus(false);
                  if (draft.trim()) addKeywords(draft);
                }}
              />

              {draft.trim() && (
                <button
                  type="button"
                  className="rfpd-add"
                  disabled={atKeywordCap}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => addKeywords(draft)}
                >
                  <Plus size={12} strokeWidth={2.6} />
                  Add
                </button>
              )}
            </div>

            <div className="rfpd-pillhead">
              <Star size={11} fill="currentColor" strokeWidth={0} />
              <span>Starred: searched first</span>
              <span className="rfpd-pillhead-dot" />
              <span>Unstarred: searched after them, within each source&apos;s limit</span>
            </div>
            <div className="rfpd-pillrail">
              <div className={`rfpd-pills${needsStar ? ' needs-star' : ''}`} ref={pillListRef} role="list" aria-label="Keywords">
                {orderedKeywords.map((kw) => (
                  <span
                    key={kw.id}
                    data-flip-id={kw.id}
                    role="listitem"
                    className={`rfpd-pill${kw.starred ? ' is-on' : ''}`}
                  >
                    <button
                      type="button"
                      className="rfpd-pill-star"
                      aria-pressed={kw.starred}
                      aria-label={kw.starred ? `Unstar ${kw.text}` : `Star ${kw.text}`}
                      title={kw.starred
                        ? 'Starred: searched first · click to unstar'
                        : 'Searched after the starred keywords · click to search it first'}
                      onClick={() => toggleStar(kw.id)}
                    >
                      <Star size={13} strokeWidth={2} fill={kw.starred ? 'currentColor' : 'none'} />
                      <span className="rfpd-pill-burst" />
                    </button>
                    <span className="rfpd-pill-text">{kw.text}</span>
                    <button
                      type="button"
                      className="rfpd-pill-x"
                      aria-label={`Remove ${kw.text}`}
                      onClick={() => removeKeyword(kw.id)}
                    >
                      <X size={11} strokeWidth={2.6} />
                    </button>
                  </span>
                ))}
              </div>
              <div className="rfpd-pillexit" ref={pillExitRef} aria-hidden="true" />
            </div>
            <div className={`rfpd-kwnote${kwNote?.warn ? ' is-warn' : ''}`} role="status" aria-live="polite">
              {kwNote?.text || ''}
            </div>
            {requiredKeywords.length > 0 && optionalKeywords.length > 0 && (
              <div className="rfpd-kwplan">
                Each keyword is searched on its own.{' '}
                {rfpSite && (
                  <>Each RFP site runs <b>{requiredKeywords.length}</b> starred + <b>{siteUnstarred}</b> unstarred
                    {' '}searches
                    {optionalKeywords.length > siteUnstarred ? ` (${optionalKeywords.length - siteUnstarred} more left out)` : ''}. </>
                )}
                {samUnstarred > 0 && `SAM.gov: up to ${samUnstarred} extra call${samUnstarred === 1 ? '' : 's'} from your daily limit. `}
                {liPicked && `LinkedIn: ${liQueries.length} quer${liQueries.length === 1 ? 'y' : 'ies'}. `}
                Everything the RFP sites and web search return is listed.
              </div>
            )}
          </section>

          {/* ── Field 2 · Connections ────────────────────────────────────── */}
          <section className="rfpd-field">
            <div className="rfpd-label">
              <Link2 size={14} strokeWidth={2.2} />
              Connections <span className="rfpd-req">*</span>
              <span className="rfpd-count">{selected.length} selected</span>
            </div>
            <div className="rfpd-sel" ref={selRef}>
              <button
                type="button"
                className={`rfpd-trigger${open ? ' is-open' : ''}`}
                aria-haspopup="listbox"
                aria-expanded={open}
                onClick={() => setOpen((o) => !o)}
              >
                {selected.length ? (
                  <span className="rfpd-trigger-val">
                    {selected.length} source{selected.length > 1 ? 's' : ''} selected
                  </span>
                ) : (
                  <span className="rfpd-trigger-val rfpd-trigger-ph">Select sources…</span>
                )}
                <ChevronDown className="rfpd-caret" size={16} strokeWidth={2.2} />
              </button>

              {open && (
                <div className="rfpd-panel" role="listbox" aria-multiselectable="true">
                  <div className="rfpd-search">
                    <Search size={14} strokeWidth={2.2} />
                    <input
                      ref={searchRef}
                      value={query}
                      placeholder="Search sources…"
                      aria-label="Search sources"
                      onChange={(e) => setQuery(e.target.value)}
                      onKeyDown={onPanelKeyDown}
                    />
                    {query && (
                      <button
                        type="button"
                        className="rfpd-chip-x"
                        aria-label="Clear search"
                        onClick={() => setQuery('')}
                      >
                        <X size={12} strokeWidth={2.6} />
                      </button>
                    )}
                  </div>

                  <div className="rfpd-list" ref={listRef}>
                    {filteredGroups.length === 0 && (
                      <div className="rfpd-empty">No source matches “{query}”.</div>
                    )}

                    {filteredGroups.map((g) => {
                      const allOn = g.items.every((i) => selected.includes(i.id));
                      return (
                        <div key={g.group}>
                          <div className="rfpd-grouphd">
                            {g.group}
                            <button
                              type="button"
                              className="rfpd-groupall"
                              onClick={() => toggleGroup(g.items)}
                            >
                              {allOn ? 'None' : 'All'}
                            </button>
                          </div>

                          {g.items.map((s) => {
                            flatIdx += 1;
                            const idx = flatIdx;
                            const on = selected.includes(s.id);
                            return (
                              <button
                                type="button"
                                key={s.id}
                                data-idx={idx}
                                role="option"
                                aria-selected={on}
                                className={`rfpd-opt${on ? ' is-on' : ''}${
                                  idx === activeIdx ? ' is-active' : ''
                                }`}
                                onMouseEnter={() => setActiveIdx(idx)}
                                onClick={() => toggleSource(s.id)}
                                disabled={!s.searchable}
                                aria-disabled={!s.searchable}
                                style={s.searchable ? undefined : { opacity: 0.5, cursor: 'not-allowed' }}
                                title={
                                  s.searchable
                                    ? `Searches ${s.domain} for each keyword`
                                    : `${s.name} has no keyword search (bot-protected or a single fixed page)`
                                }
                              >
                                <span className="rfpd-box">
                                  {on && <Check size={11} strokeWidth={3.2} />}
                                </span>
                                <span className="rfpd-opt-main">
                                  <span className="rfpd-opt-name">{s.name}</span>
                                  <span className="rfpd-opt-dom">{s.domain}</span>
                                </span>
                                <span className="rfpd-status">
                                  <span className={`rfpd-dot${s.searchable ? ' is-live' : ''}`} />
                                  {s.searchable ? 'Keyword search' : 'No keyword search'}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      );
                    })}
                  </div>

                  <div className="rfpd-panelft">
                    {allSources.length} connection{allSources.length === 1 ? '' : 's'} available
                    <button
                      type="button"
                      className="rfpd-linkbtn"
                      disabled={!selected.length}
                      onClick={() => pick([])}
                    >
                      Clear all
                    </button>
                  </div>
                </div>
              )}
            </div>

            {selected.length > 0 && (
              <div className="rfpd-selected">
                {selected.map((id) => {
                  const s = sourceById[id];
                  if (!s) return null;
                  return (
                    <span className="rfpd-schip" key={id}>
                      <span className={`rfpd-dot${s.searchable ? ' is-live' : ''}`} />
                      {s.name}
                      <button
                        type="button"
                        className="rfpd-chip-x"
                        aria-label={`Remove ${s.name}`}
                        onClick={() => toggleSource(id)}
                      >
                        <X size={11} strokeWidth={2.6} />
                      </button>
                    </span>
                  );
                })}
              </div>
            )}

            {liPicked && (
              <div className={`rfpd-limode${liBlocked ? ' is-warn' : ''}`}>
                <span style={{ flex: '1 1 260px' }}>
                  <b>LinkedIn posts</b> runs the LinkedIn Feed harvest (as in Source Runs) for each
                  keyword on the connected LinkedIn account. It takes several minutes and
                  no other harvest can run alongside it.
                  {liBlocked && ' Another harvest is running right now.'}
                </span>
                <select value={liMode} onChange={(e) => setLiMode(e.target.value)}
                  disabled={liRunning} aria-label="Where to read LinkedIn posts">
                  {LI_MODES.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
                </select>
              </div>
            )}
          </section>

          {/* ── Field 3 · Locations (web search only) ────────────────────── */}
          {webPicked && webSource && (
            <section className="rfpd-field">
              <div className="rfpd-label">
                <Search size={14} strokeWidth={2.2} />
                Web search locations
                <span className="rfpd-count">{pickedLocations.length || 'no'} picked</span>
              </div>
              <p className="rfpd-hint">
                Web search adds each picked location to its searches (e.g. “invitation to tender
                catering United Arab Emirates”). Pick none to search without a location.
              </p>
              <div className="rfpd-locs" role="group" aria-label="Web search locations">
                {locationChoices.map((loc) => {
                  const on = pickedLocations.includes(loc);
                  return (
                    <button type="button" key={loc} className={`rfpd-loc${on ? ' is-on' : ''}`}
                      aria-pressed={on} onClick={() => toggleLocation(loc)}>
                      {on && <Check size={11} strokeWidth={3} />}
                      {loc}
                    </button>
                  );
                })}
                <input
                  className="rfpd-locinput"
                  value={locDraft}
                  placeholder="+ Add a location"
                  aria-label="Add a location"
                  onChange={(e) => setLocDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ',') {
                      e.preventDefault();
                      addLocation(locDraft);
                    }
                  }}
                  onBlur={() => locDraft.trim() && addLocation(locDraft)}
                />
              </div>
              <div className="rfpd-webplan">
                Runs <b>{webWillRun}</b> web search{webWillRun === 1 ? '' : 'es'}
                {webPossible > webWillRun
                  ? ` of ${webPossible} possible (capped at ${webSource.max_searches} per run; the least important phrasings are left out)`
                  : ''}
                {' '}· tender, buyer-request and news phrasings for each starred keyword
                {unstarredFor(webSource) > 0 ? ', then for each unstarred keyword (cut first when capped)' : ''}.
              </div>
            </section>
          )}

          </div>

          {/* ── actions ──────────────────────────────────────────────────── */}
          <div className="rfpd-foot">
            {footWarn && (
              <span className="rfpd-warn" title={footWarn.title}>
                <AlertCircle size={14} strokeWidth={2.2} />
                {footWarn.text}
              </span>
            )}
            <span className="rfpd-spacer" />
            <button type="button" className="ha-btn ha-btn-secondary" onClick={closeForm}
              style={{ height: 36, padding: '0 14px' }}>
              Cancel
            </button>
            <button
              type="button"
              className="ha-btn ha-btn-secondary"
              style={{ height: 36, padding: '0 14px' }}
              onClick={reset}
              disabled={keywordsAtDefault && !draft && !selected.length}
            >
              <RotateCcw size={14} strokeWidth={2.2} />
              Reset
            </button>
            <button
              type="button"
              className="ha-btn ha-btn-primary"
              style={{ height: 36, padding: '0 16px', opacity: !ready || busy ? 0.55 : 1, cursor: !ready || busy ? 'not-allowed' : 'pointer' }}
              onClick={runSearch}
              disabled={!ready || busy}
            >
              {busy ? (
                <>
                  <Loader2 className="rfpd-spin" size={15} strokeWidth={2.4} />
                  Searching…
                </>
              ) : (
                <>
                  <Search size={15} strokeWidth={2.4} />
                  Run search
                </>
              )}
            </button>
          </div>
        </div>
        </div>
      )}
    </>
  );
}
