/**
 * RFPDiscovery.jsx — HarvestAgent
 * -----------------------------------------------------------------------------
 * New search page for RFP / tender harvesting.
 *
 *   Field 1 · Keywords     manual multi-add (Enter, comma or Tab commits a keyword;
 *                          paste splits on commas / newlines). Keywords show as
 *                          pills below the input: a blue star marks a keyword as
 *                          required (data is fetched for it), an empty star is a
 *                          suggestion that is not searched. "Dynamics 365" is
 *                          always required. Pills animate with FLIP (useFlipList).
 *   Field 2 · Connections  grouped multi-select of the sites where governments
 *                          and companies publish RFPs
 *
 * API (Dynamics 365 lead radar, ai-harvest-agent/app/dynamic365/routes.py)
 *   GET  /dynamic365/connections   -> the Connections picker
 *   GET  /dynamic365/requests      -> table rows (?keywords=&sources=)
 *   POST /dynamic365/runs          -> start a crawl { keywords, sources }; 409 while
 *                                     another run is active (detail.run = that run)
 *   GET  /dynamic365/runs[/{id}]   -> poll progress { status, done, total, current }
 */

import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { getD365Connections, getD365Requests, getD365Run, listD365Runs, startD365Run } from '../api';
import { openInNewTab } from '../lib/openLink';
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

const MAX_KEYWORDS = 25; // required (starred) keywords per run; the API caps the list at 25

/* ── keyword pills ───────────────────────────────────────────────────────────
 * Each keyword is { id, text, starred, locked }. Starred = required, so it is
 * sent to POST /dynamic365/runs; unstarred pills are suggestions only.
 * ------------------------------------------------------------------------- */
const LOCKED_KEYWORD = 'Dynamics 365';
const SUGGESTED_KEYWORDS = [
  'Business Central',
  'Power Platform',
  'Dynamics CRM',
  'D365 Finance & Operations',
  'ERP implementation',
];
let kwSeq = 0;
const newKeyword = (text, starred, locked = false) => ({ id: `kw${++kwSeq}`, text, starred, locked });
const seedKeywords = () => [
  newKeyword(LOCKED_KEYWORD, true, true),
  ...SUGGESTED_KEYWORDS.map((t) => newKeyword(t, false)),
];
// required first (Dynamics 365 leads), then starred, then suggestions; stable within a group
const orderKeywords = (list) =>
  [...list].sort((a, b) => b.locked - a.locked || b.starred - a.starred);
const countStarred = (list) => list.filter((k) => k.starred).length;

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

function shakePill(pill) {
  if (!pill || !canAnimate()) return;
  pill.animate(
    [{ transform: 'none' }, { transform: 'translateX(-5px)' }, { transform: 'translateX(4px)' },
     { transform: 'translateX(-2px)' }, { transform: 'none' }],
    { duration: 360 }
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

/** Still open first, undated next, already closed last. */
const openRank = (row) => {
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
      <td className="ha-td">{row.keyword ? <span className="rfpd-kwtag">{row.keyword}</span> : '—'}</td>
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
.rfpd-pill.is-locked{background:${T.primary};border-color:${T.primary};color:#fff;padding-right:10px;}
.rfpd-pill.is-new{z-index:5;}
.rfpd-pill-text{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;}
.rfpd-pill-star,.rfpd-pill-x{display:grid;place-items:center;flex:none;border:0;padding:0;
  background:transparent;color:#94A3B8;border-radius:50%;cursor:pointer;transition:background-color .12s,color .12s;}
.rfpd-pill-star{position:relative;width:20px;height:20px;}
.rfpd-pill-star:hover{color:${T.primary};background:#DBEAFE;}
.rfpd-pill.is-on .rfpd-pill-star{color:${T.primary};}
.rfpd-pill.is-locked .rfpd-pill-star{color:#fff;cursor:default;}
.rfpd-pill.is-locked .rfpd-pill-star:hover{background:rgba(255,255,255,.18);}
.rfpd-pill-burst{position:absolute;inset:0;border-radius:50%;border:2px solid ${T.primary};opacity:0;pointer-events:none;}
.rfpd-pill-x{width:17px;height:17px;}
.rfpd-pill-x:hover{background:#DBEAFE;color:${T.secondary};}
.rfpd-pill-req{font-size:10px;font-weight:600;letter-spacing:.05em;text-transform:uppercase;opacity:.85;}
.rfpd-kwnote{min-height:18px;margin-top:8px;font-size:12px;color:${T.muted};}
.rfpd-kwnote.is-warn{color:#B45309;}
@media (prefers-reduced-motion:reduce){.rfpd-pill{transition:none;}}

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
  const atKeywordCap = requiredKeywords.length >= MAX_KEYWORDS;
  const captureFlip = useFlipList(pillListRef, pillExitRef, keywords);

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

  /* results + the backend run being followed */
  const [view, setView] = useState('results'); // results (landing list) | search (new request)
  const [loadingRows, setLoadingRows] = useState(true);
  const [loadError, setLoadError] = useState(null);
  const [run, setRun] = useState(null); // GET /dynamic365/runs/{id} while status === 'running'
  const [lastRun, setLastRun] = useState(null); // the most recent finished run (report under the table)
  // What the table shows: null = every saved lead; { keywords, sources } = what a search found.
  const [scope, setScope] = useState(null);
  const [runError, setRunError] = useState(null);
  const [results, setResults] = useState([]);
  const [sortBy, setSortBy] = useState('match'); // match | due
  const [fSources, setFSources] = useState([]);
  const [fKinds, setFKinds] = useState([]);
  const [fKeywords, setFKeywords] = useState([]);
  const [fDue, setFDue] = useState('any');
  const [fContact, setFContact] = useState('any');
  const [openFacet, setOpenFacet] = useState(null);
  const [elapsed, setElapsed] = useState(0);
  const running = Boolean(run);

  /* ---- data loading ---- */
  const loadAll = useCallback(async () => {
    setLoadingRows(true);
    setLoadError(null);
    try {
      const [groups, rows, runs] = await Promise.all([
        getD365Connections(),
        getD365Requests(),
        listD365Runs().catch(() => []),
      ]);
      setSourceGroups(groups);
      setResults(rows);
      if (!pickedRef.current) {
        // only sites with a keyword search can be part of a search run
        setSelected(groups.flatMap((g) => g.items).filter((s) => s.searchable).map((s) => s.id));
      }
      // Re-attach to a search still running on the server (page reload, another tab).
      const active = runs.find((r) => r.status === 'running');
      if (active) setRun(active);
    } catch (err) {
      setLoadError(err.message || 'Could not load RFP Discovery data.');
    } finally {
      setLoadingRows(false);
    }
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  /* back from a search's results to every saved lead */
  const showAll = async () => {
    setScope(null);
    clearFilters();
    setLoadingRows(true);
    try {
      setResults(await getD365Requests());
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
        const rows = await getD365Requests(found || {});
        if (cancelled) return;
        setScope(found);
        setResults(rows);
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
  }, [runId]);

  /* run clock, from the server's start time so a re-attached run shows its real age */
  const startedAt = run?.started_at;
  useEffect(() => {
    if (!startedAt) return undefined;
    const t0 = Date.parse(startedAt);
    const tick = () => setElapsed(Math.max(0, Date.now() - t0));
    tick();
    const id = setInterval(tick, 200);
    return () => clearInterval(id);
  }, [startedAt]);

  /* ---- keyword helpers ---- */
  const pillEl = (id) => pillListRef.current?.querySelector(`[data-flip-id="${id}"]`);

  // Typed keywords are added as required (starred). Each one morphs out of the input
  // from the spot where its text was typed.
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
        if (hit.starred) {
          pop.push(hit.id);
        } else if (countStarred(next) < MAX_KEYWORDS) {
          next = next.map((k) => (k.id === hit.id ? { ...k, starred: true } : k));
          pop.push(hit.id);
        } else capped = true;
        continue;
      }
      if (countStarred(next) >= MAX_KEYWORDS) {
        capped = true;
        break;
      }
      const kw = newKeyword(p.text, true);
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
    if (capped) setKwNote({ text: `You can require up to ${MAX_KEYWORDS} keywords per search.`, warn: true });
    else if (dupes && !added) setKwNote({ text: 'That keyword is already in the list. It is marked required now.' });
    else setKwNote(null);
  };

  const removeKeyword = (id) => {
    captureFlip();
    setKeywords((prev) => prev.filter((k) => k.id !== id || k.locked));
    setKwNote(null);
  };

  const toggleStar = (id) => {
    const kw = keywords.find((k) => k.id === id);
    if (!kw) return;
    if (kw.locked) {
      shakePill(pillEl(id));
      setKwNote({ text: `${kw.text} is always required for this search.`, warn: true });
      return;
    }
    if (!kw.starred && atKeywordCap) {
      shakePill(pillEl(id));
      setKwNote({ text: `You can require up to ${MAX_KEYWORDS} keywords per search.`, warn: true });
      return;
    }
    captureFlip({ pop: kw.starred ? [] : [id] });
    setKeywords((prev) => prev.map((k) => (k.id === id ? { ...k, starred: !k.starred } : k)));
    setKwNote(null);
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
  const ready = requiredKeywords.length > 0 && selected.length > 0;
  const keywordsAtDefault =
    keywords.length === SUGGESTED_KEYWORDS.length + 1 && requiredKeywords.length === 1;

  const reset = () => {
    captureFlip();
    setKeywords(seedKeywords());
    setKwNote(null);
    setDraft('');
    pick([]);
    setQuery('');
  };

  const runSearch = async () => {
    if (!ready || running) return;
    // only required (starred) keywords are searched; Dynamics 365 is always first
    const payload = { keywords: requiredKeywords, sources: selected };

    // hand off to the host router when one is wired up, otherwise run it here
    if (onSearch) {
      const handled = onSearch(payload);
      if (handled === true) return;
    }

    clearFilters();
    setOpen(false);
    setRunError(null);
    setElapsed(0);
    setView('results');
    try {
      setRun(await startD365Run(payload));
    } catch (err) {
      // 409: one crawl at a time (one headless browser) — follow the one already going
      const busy = err.status === 409 ? err.body?.detail?.run : null;
      if (busy) {
        setRun(busy);
        setRunError('Another search was already running, so its progress is shown instead. Run yours when it finishes.');
      } else {
        setRunError(err.message || 'Could not start the search.');
      }
    }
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
      keywords: facet(results, 'keyword'),
    }),
    [results]
  );

  const filtered = useMemo(
    () =>
      results.filter(
        (r) =>
          (!fSources.length || fSources.includes(r.sourceName)) &&
          (!fKinds.length || fKinds.includes(r.type)) &&
          (!fKeywords.length || fKeywords.includes(r.keyword)) &&
          passesDeadline(r, fDue) &&
          passesContact(r, fContact)
      ),
    [results, fSources, fKinds, fKeywords, fDue, fContact]
  );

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

  const filterCount =
    fSources.length +
    fKinds.length +
    fKeywords.length +
    (fDue !== 'any' ? 1 : 0) +
    (fContact !== 'any' ? 1 : 0);

  const clearFilters = () => {
    setFSources([]);
    setFKinds([]);
    setFKeywords([]);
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

  /* ── requests list (landing page) ─────────────────────────────────────── */
  const listPage = (() => {
    const allOpen = results.filter((r) => openRank(r) === 0).length;
    const closingSoon = results.filter((r) => { const d = daysUntil(r.due); return d !== null && d >= 0 && d <= 7; }).length;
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
                ? `Running search across ${runChannels} connection${runChannels === 1 ? '' : 's'}…`
                : `${results.length} business request${results.length === 1 ? '' : 's'} · ${allOpen} still open`}
            </p>
          </div>
          <div className="ha-pagehead-actions">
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

          {loadError && (
            <div className="rfpd-alert">
              <AlertCircle size={15} strokeWidth={2.2} />
              <span>Could not load RFP Discovery data: {loadError}</span>
              <button type="button" className="rfpd-fclear" onClick={loadAll}>Retry</button>
            </div>
          )}
          {scope && !running && (
            <div className="rfpd-scope">
              <Search size={14} strokeWidth={2.4} />
              <span>
                {results.length} result{results.length === 1 ? '' : 's'} found by searching{' '}
                {scope.sources.map((id) => sourceById[id]?.name || id).join(', ')} for{' '}
                {scope.keywords.map((k) => `“${k}”`).join(', ')}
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
            <div className="ha-table-scroll">
              <table className="ha-table" style={{ minWidth: 1180 }}>
                <thead className="ha-thead">
                  <tr>
                    <th className="ha-th" style={{ width: '27%' }}>Request</th>
                    <th className="ha-th" style={{ width: '16%' }}>Buyer</th>
                    <th className="ha-th" style={{ width: '9%' }}>Source</th>
                    <th className="ha-th" style={{ width: '9%' }}>Keyword</th>
                    <th className="ha-th" style={{ width: '7%' }}>Value</th>
                    <th className="ha-th" style={{ width: '11%' }}>Deadline</th>
                    <th className="ha-th" style={{ width: '6%' }}>Match</th>
                    <th className="ha-th" style={{ width: '15%' }}>Contact</th>
                  </tr>
                </thead>
                <tbody>
                  {(running || loadingRows) && [0, 1, 2].map((i) => <SkeletonTr key={i} cols={COLS} />)}
                  {!running && !loadingRows && sorted.length === 0 && (
                    <tr><td className="ha-td" colSpan={COLS} style={{ textAlign: 'center', padding: '56px 16px', color: T.muted }}>
                      <Inbox size={30} color={T.primary} style={{ opacity: 0.5 }} />
                      <div style={{ margin: '10px 0 4px', fontWeight: 600, color: T.text, fontSize: 15 }}>
                        {filterCount
                          ? 'No requests match these filters'
                          : scope ? 'The search found nothing' : 'No business requests yet'}
                      </div>
                      {filterCount
                        ? <button type="button" className="rfpd-fclear" onClick={clearFilters}>Clear filters</button>
                        : scope
                          ? <div style={{ fontSize: 13 }}>
                              No results on these sites for these keywords (see the run details below).{' '}
                              <button type="button" className="rfpd-fclear" onClick={showAll}>Show all saved leads</button>
                            </div>
                          : <div style={{ fontSize: 13 }}>Click Add to search RFP sources by keyword.</div>}
                    </td></tr>
                  )}
                  {sorted.map((row) => (
                    // No detail page yet: a row opens the notice / article it came from.
                    <RequestTr key={row.id} row={row} onOpen={onOpenRequest || openSource} />
                  ))}
                </tbody>
              </table>
            </div>
          </div>
          {!running && report && (
            <div style={{ fontSize: 12, color: T.muted }}>
              Last search read {report.succeeded} of {report.sources} page{report.sources === 1 ? '' : 's'} and
              saved {report.rows} row{report.rows === 1 ? '' : 's'}
              {lastRun.finished_at && lastRun.started_at
                ? ` in ${fmtSecs(Date.parse(lastRun.finished_at) - Date.parse(lastRun.started_at))}`
                : ''}.
              {report.searches?.length > 0 && (
                <div style={{ marginTop: 2 }}>
                  {report.searches
                    .map((s) => {
                      const site = `${sourceById[s.channel]?.name || s.channel} “${s.keyword}”`;
                      if (s.error) return `${site}: search failed`;
                      // llm: the LLM picked the relevant ones out of what the site returned;
                      // site: LLM off/unreachable, the site's own top results were taken as-is
                      return s.checked_by === 'llm'
                        ? `${site}: ${s.found} of ${s.candidates} judged relevant`
                        : `${site}: ${s.found} found`;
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
              <span className="rfpd-count" title="Required keywords in this search">
                {requiredKeywords.length}/{MAX_KEYWORDS}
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
              <span>Starred keywords are required and get searched</span>
              <span className="rfpd-pillhead-dot" />
              <span>Click a star to require a suggestion</span>
            </div>
            <div className="rfpd-pillrail">
              <div className="rfpd-pills" ref={pillListRef} role="list" aria-label="Keywords">
                {orderedKeywords.map((kw) => (
                  <span
                    key={kw.id}
                    data-flip-id={kw.id}
                    role="listitem"
                    className={`rfpd-pill${kw.locked ? ' is-locked' : kw.starred ? ' is-on' : ''}`}
                  >
                    <button
                      type="button"
                      className="rfpd-pill-star"
                      aria-pressed={kw.starred}
                      aria-label={
                        kw.locked
                          ? `${kw.text} is always required`
                          : kw.starred
                            ? `Stop requiring ${kw.text}`
                            : `Require ${kw.text}`
                      }
                      title={
                        kw.locked
                          ? 'Always required'
                          : kw.starred
                            ? 'Required · click to make it a suggestion'
                            : 'Click to require this keyword'
                      }
                      onClick={() => toggleStar(kw.id)}
                    >
                      <Star size={13} strokeWidth={2} fill={kw.starred ? 'currentColor' : 'none'} />
                      <span className="rfpd-pill-burst" />
                    </button>
                    <span className="rfpd-pill-text">{kw.text}</span>
                    {kw.locked ? (
                      <span className="rfpd-pill-req">Required</span>
                    ) : (
                      <button
                        type="button"
                        className="rfpd-pill-x"
                        aria-label={`Remove ${kw.text}`}
                        onClick={() => removeKeyword(kw.id)}
                      >
                        <X size={11} strokeWidth={2.6} />
                      </button>
                    )}
                  </span>
                ))}
              </div>
              <div className="rfpd-pillexit" ref={pillExitRef} aria-hidden="true" />
            </div>
            <div className={`rfpd-kwnote${kwNote?.warn ? ' is-warn' : ''}`} role="status" aria-live="polite">
              {kwNote?.text || ''}
            </div>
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
          </section>

          </div>

          {/* ── actions ──────────────────────────────────────────────────── */}
          <div className="rfpd-foot">
            {unsearchable > 0 && (
              <span className="rfpd-warn" title="These sources are bot-protected or single fixed pages, so they can't be searched by keyword.">
                <AlertCircle size={14} strokeWidth={2.2} />
                {unsearchable} source{unsearchable > 1 ? 's have' : ' has'} no keyword search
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
              style={{ height: 36, padding: '0 16px', opacity: !ready || running ? 0.55 : 1, cursor: !ready || running ? 'not-allowed' : 'pointer' }}
              onClick={runSearch}
              disabled={!ready || running}
            >
              {running ? (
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
