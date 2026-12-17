/**
 * RFPDiscovery.jsx — HarvestAgent
 * -----------------------------------------------------------------------------
 * New search page for RFP / tender harvesting.
 *
 *   Field 1 · Keywords     manual multi-add (Enter, comma or Tab commits a chip;
 *                          paste splits on commas / newlines; Backspace pops)
 *   Field 2 · Connections  grouped multi-select of the sites where governments
 *                          and companies publish RFPs
 *
 * API TODOs
 *   GET  /sources/rfp                  -> replace SOURCE_GROUPS with live rows
 *                                         from the `sources` table
 *   POST /harvest/rfp/search           -> { keywords: string[], sources: string[] }
 *                                         returns { runId }
 *   GET  /harvest/runs/{runId}         -> poll for harvest status
 */

import React, { useEffect, useMemo, useRef, useState } from 'react';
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

const MAX_KEYWORDS = 25;

/* ── connection catalogue ─────────────────────────────────────────────────────
 * `connected: true` marks a source that already has credentials / a harvester
 * configured. Everything else needs setup before a run will return rows.
 * TODO: API — GET /sources/rfp
 * ------------------------------------------------------------------------- */
const SOURCE_GROUPS = [
  {
    group: 'Government · US Federal',
    items: [
      { id: 'sam-gov', name: 'SAM.gov', domain: 'sam.gov', connected: true },
      { id: 'gsa-ebuy', name: 'GSA eBuy', domain: 'ebuy.gsa.gov' },
    ],
  },
  {
    group: 'Government · US State, Local & Education',
    items: [
      { id: 'bidnet-direct', name: 'BidNet Direct', domain: 'bidnetdirect.com', connected: true },
      { id: 'demandstar', name: 'Euna OpenBid (DemandStar)', domain: 'demandstar.com' },
      { id: 'periscope-s2g', name: 'Periscope S2G', domain: 'periscopeholdings.com' },
      { id: 'bonfire', name: 'Bonfire', domain: 'bonfirehub.com' },
      { id: 'ionwave', name: 'IonWave', domain: 'ionwave.net' },
      { id: 'planetbids', name: 'PlanetBids', domain: 'planetbids.com' },
      { id: 'opengov', name: 'OpenGov Procurement', domain: 'opengov.com' },
      { id: 'public-purchase', name: 'Public Purchase', domain: 'publicpurchase.com' },
      { id: 'vendor-registry', name: 'Vendor Registry', domain: 'vendorregistry.com' },
    ],
  },
  {
    group: 'Government · India',
    items: [
      { id: 'gem', name: 'Government e-Marketplace (GeM)', domain: 'gem.gov.in', connected: true },
      { id: 'cppp', name: 'Central Public Procurement Portal', domain: 'eprocure.gov.in', connected: true },
      { id: 'ireps', name: 'IREPS — Indian Railways', domain: 'ireps.gov.in' },
      { id: 'tendertiger', name: 'TenderTiger', domain: 'tendertiger.com' },
      { id: 'bidassist', name: 'BidAssist', domain: 'bidassist.com' },
      { id: 'tender247', name: 'Tender247', domain: 'tender247.com' },
    ],
  },
  {
    group: 'Government · Europe & UK',
    items: [
      { id: 'ted-eu', name: 'TED — Tenders Electronic Daily', domain: 'ted.europa.eu', connected: true },
      { id: 'eu-funding', name: 'EU Funding & Tenders Portal', domain: 'ec.europa.eu' },
      { id: 'uk-fts', name: 'Find a Tender', domain: 'find-tender.service.gov.uk' },
      { id: 'uk-cf', name: 'Contracts Finder', domain: 'gov.uk/contracts-finder' },
      { id: 'boamp', name: 'BOAMP — France', domain: 'boamp.fr' },
      { id: 'tenderned', name: 'TenderNed — Netherlands', domain: 'tenderned.nl' },
    ],
  },
  {
    group: 'Government · APAC, Canada & Middle East',
    items: [
      { id: 'canadabuys', name: 'CanadaBuys', domain: 'canadabuys.canada.ca' },
      { id: 'merx', name: 'MERX', domain: 'merx.com' },
      { id: 'austender', name: 'AusTender', domain: 'tenders.gov.au' },
      { id: 'gebiz', name: 'GeBIZ — Singapore', domain: 'gebiz.gov.sg' },
      { id: 'koneps', name: 'KONEPS — South Korea', domain: 'g2b.go.kr' },
      { id: 'etimad', name: 'Etimad — Saudi Arabia', domain: 'tenders.etimad.sa' },
    ],
  },
  {
    group: 'Multilateral & Development',
    items: [
      { id: 'ungm', name: 'UN Global Marketplace', domain: 'ungm.org', connected: true },
      { id: 'worldbank', name: 'World Bank Procurement', domain: 'projects.worldbank.org' },
      { id: 'undb', name: 'UN Development Business', domain: 'devbusiness.un.org' },
      { id: 'dgmarket', name: 'dgMarket', domain: 'dgmarket.com' },
      { id: 'devex', name: 'Devex Funding', domain: 'devex.com' },
      { id: 'adb', name: 'Asian Development Bank', domain: 'adb.org' },
      { id: 'afdb', name: 'African Development Bank', domain: 'afdb.org' },
    ],
  },
  {
    group: 'Aggregators & Market Intelligence',
    items: [
      { id: 'govwin', name: 'Deltek GovWin IQ', domain: 'deltek.com' },
      { id: 'govtribe', name: 'GovTribe', domain: 'govtribe.com' },
      { id: 'highergov', name: 'HigherGov', domain: 'highergov.com' },
      { id: 'bidprime', name: 'BidPrime', domain: 'bidprime.com' },
      { id: 'instantmarkets', name: 'InstantMarkets', domain: 'instantmarkets.com' },
      { id: 'govspend', name: 'GovSpend', domain: 'govspend.com' },
      { id: 'bidbanana', name: 'Bid Banana', domain: 'bidbanana.com' },
      { id: 'findrfp', name: 'FindRFP', domain: 'findrfp.com' },
      { id: 'rfpmart', name: 'RFPMart', domain: 'rfpmart.com' },
      { id: 'rfpdb', name: 'The RFP Database', domain: 'rfpdb.com' },
      { id: 'openopps', name: 'Open Opps', domain: 'openopps.com' },
    ],
  },
  {
    group: 'Private & Enterprise',
    items: [
      { id: 'sap-discovery', name: 'SAP Business Network Discovery', domain: 'sap.com' },
      { id: 'jaggaer', name: 'JAGGAER', domain: 'jaggaer.com' },
      { id: 'proactis', name: 'Proactis', domain: 'proactis.com' },
      { id: 'in-tend', name: 'In-tend', domain: 'in-tend.co.uk' },
      { id: 'coupa', name: 'Coupa', domain: 'coupa.com' },
      { id: 'constructconnect', name: 'ConstructConnect', domain: 'constructconnect.com' },
    ],
  },
];

const ALL_SOURCES = SOURCE_GROUPS.flatMap((g) => g.items);
const SOURCE_BY_ID = Object.fromEntries(ALL_SOURCES.map((s) => [s.id, s]));
const GROUP_BY_ID = Object.fromEntries(
  SOURCE_GROUPS.flatMap((g) => g.items.map((i) => [i.id, g.group]))
);

/* ── demo results ─────────────────────────────────────────────────────────────
 * Stand-in for the harvester until POST /harvest/rfp/search is live. Rows are
 * derived deterministically from the keywords + selected sources, so the same
 * search always returns the same list.
 * TODO: API — delete this whole block once the endpoint returns real rows.
 * ------------------------------------------------------------------------- */
const BUYERS = {
  'Government · US Federal': {
    loc: 'Washington, DC',
    cur: 'USD',
    locale: 'en-US',
    orgs: [
      'U.S. General Services Administration',
      'Department of Veterans Affairs',
      'Department of Transportation',
      'Defense Logistics Agency',
      'Department of Energy',
    ],
  },
  'Government · US State, Local & Education': {
    loc: 'Austin, TX',
    cur: 'USD',
    locale: 'en-US',
    orgs: [
      'State of Texas — DIR',
      'City of Phoenix',
      'Los Angeles Unified School District',
      'King County, WA',
      'University of Michigan',
    ],
  },
  'Government · India': {
    loc: 'New Delhi, IN',
    cur: 'INR',
    locale: 'en-IN',
    orgs: [
      'Ministry of Electronics & IT',
      'NTPC Limited',
      'Indian Railways — CRIS',
      'Airports Authority of India',
      'State Bank of India',
    ],
  },
  'Government · Europe & UK': {
    loc: 'Brussels, BE',
    cur: 'EUR',
    locale: 'en-IE',
    orgs: [
      'European Commission — DG CONNECT',
      'NHS England',
      'Deutsche Bahn AG',
      'City of Amsterdam',
      'Nordic Council of Ministers',
    ],
  },
  'Government · APAC, Canada & Middle East': {
    loc: 'Singapore, SG',
    cur: 'USD',
    locale: 'en-US',
    orgs: [
      'Shared Services Canada',
      'GovTech Singapore',
      'Services Australia',
      'Saudi Data & AI Authority',
      'Dubai Digital Authority',
    ],
  },
  'Multilateral & Development': {
    loc: 'Remote / Global',
    cur: 'USD',
    locale: 'en-US',
    orgs: ['UNDP', 'UNICEF Supply Division', 'World Bank Group', 'Asian Development Bank', 'WFP'],
  },
  'Aggregators & Market Intelligence': {
    loc: 'Multiple locations',
    cur: 'USD',
    locale: 'en-US',
    orgs: [
      'Metro Water District',
      'Regional Transit Authority',
      'County of Marin',
      'Statewide Purchasing Co-op',
      'Community College District',
    ],
  },
  'Private & Enterprise': {
    loc: 'Bengaluru, IN',
    cur: 'USD',
    locale: 'en-US',
    orgs: ['Unilever', 'Siemens AG', 'HSBC Technology', 'A.P. Moller — Maersk', 'Johnson Controls'],
  },
};

const PROGRAMS = [
  'enterprise data platform',
  'citizen services portal',
  'cloud migration programme',
  'workforce augmentation',
  'analytics modernisation',
  'legacy system replacement',
  'digital transformation programme',
];

const TITLE_TEMPLATES = [
  (k, p) => `${cap(k)} services for ${p}`,
  (k, p) => `Request for proposal — ${k} for ${p}`,
  (k) => `${cap(k)} consulting and implementation services`,
  (k, p) => `Framework agreement for ${k} (${p})`,
  (k) => `${cap(k)} support and managed services`,
  (k, p) => `${cap(p)}: ${k} partner selection`,
];

const DOC_TYPES = ['RFP', 'RFQ', 'EOI', 'Tender', 'RFI'];

function cap(s) {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

function hash(str) {
  let h = 2166136261;
  for (let i = 0; i < str.length; i += 1) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

/* Real solicitations captured 17 Dec 2026 — used so the list looks like the real
 * feed. Dates and reference numbers are as published; anything not published is
 * left null rather than invented. */
const SEED_RESULTS = [
  {
    id: 'evamosc',
    type: 'RFP',
    title: 'EVAMOSC Support Services — enterprise cost analytics and data platform',
    buyer: 'Washington Headquarters Services',
    location: 'Washington, DC',
    sourceName: 'SAM.gov',
    ref: 'HQ003427RE003',
    posted: '2026-12-16',
    due: null,
    value: 100000000,
    currency: 'USD',
    locale: 'en-US',
    // Published WHS point of contact for the EVAMOSC procurement (Acquisition
    // Directorate, Alexandria VA). No phone is published alongside it.
    contactName: 'Ronica L. Shelton, Contracting Officer',
    email: 'ronica.l.shelton.civ@mail.mil',
    phone: null,
    tags: ['data', 'data engineering', 'analytics', 'data platform', 'business intelligence', 'database'],
  },
  {
    id: 'reclamation-tsc',
    type: 'RFQ',
    title: 'IT TSC — Data Analytics and Services',
    buyer: 'Bureau of Reclamation (Dept. of the Interior)',
    location: 'Denver, CO',
    sourceName: 'SAM.gov',
    ref: '140RR027Q0029',
    posted: '2026-11-26',
    due: '2026-12-01',
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['data', 'analytics', 'data engineering', 'it services'],
  },
  {
    id: 'cdw-hydra',
    type: 'RFP',
    title: 'Compliance Data Warehouse, Analytics, Geospatial Services and Operational Support',
    buyer: 'US federal agency',
    location: 'United States',
    sourceName: 'SAM.gov',
    ref: null,
    posted: '2026-11-18',
    due: '2026-11-30',
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['data', 'data warehouse', 'analytics', 'data engineering', 'geospatial'],
  },
  {
    id: 'gpa-bi',
    type: 'RFP',
    title: 'Business Intelligence and Data Analytic Solution',
    buyer: '1GPA Cooperative',
    location: 'Arizona',
    sourceName: 'RFPMart',
    ref: 'SW-120651',
    posted: null,
    due: '2026-12-09',
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['business intelligence', 'analytics', 'data', 'visualization'],
  },
  {
    id: 'ontario-asset',
    type: 'Tender',
    title: 'Asset Data Information Services',
    buyer: 'Government authority — Ontario',
    location: 'Ontario, Canada',
    sourceName: 'RFPMart',
    ref: 'DRA-12211',
    posted: '2026-11-21',
    due: '2026-12-18',
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['data', 'asset data', 'data engineering'],
  },
  {
    id: 'ny-traffic',
    type: 'RFP',
    title: 'Traffic Data Collection System',
    buyer: 'Government authority — New York',
    location: 'New York',
    sourceName: 'RFPMart',
    ref: 'DRA-12207',
    posted: '2026-11-20',
    due: '2026-12-18',
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['data', 'data collection', 'analytics'],
  },
  {
    id: 'richland-analytical',
    type: 'RFP',
    title: 'Accredited Analytical Services',
    buyer: 'Government authority — Richland, WA',
    location: 'Richland, WA',
    sourceName: 'RFPMart',
    ref: 'DRA-12208',
    posted: '2026-11-21',
    due: '2026-12-03',
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['analytics', 'analytical', 'data'],
  },
  {
    id: 'dc-temp-staffing',
    type: 'RFP',
    title: 'Temporary Staffing Agency Services',
    buyer: 'Government authority — Washington, DC',
    location: 'Washington, DC',
    sourceName: 'RFPMart',
    ref: 'STAFF-17182',
    posted: null,
    due: '2026-12-18',
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['staffing', 'recruitment', 'staff augmentation', 'temporary staffing', 'hiring'],
  },
  {
    id: 'carlsbad-it-staffing',
    type: 'RFP',
    title: 'IT Technician Staffing Services',
    buyer: 'Government authority — Carlsbad, NM',
    location: 'Carlsbad, NM',
    sourceName: 'RFPMart',
    ref: 'STAFF-17159',
    posted: null,
    due: '2026-12-01',
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['staffing', 'it staffing', 'recruitment', 'staff augmentation'],
  },
  {
    id: 'nysits-temp-it',
    type: 'RFP',
    title: 'Temporary IT Staffing Services: Software Developers and Project Managers',
    buyer: 'New York State Office of Information Technology Services',
    location: 'New York, NY',
    sourceName: 'BidSparq',
    ref: null,
    posted: null,
    due: null,
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['staffing', 'it staffing', 'software development', 'recruitment', 'project management'],
  },
  {
    id: 'mcts-staffing',
    type: 'RFP',
    title: 'IT Staffing Services — direct hire placement, task-order basis',
    buyer: 'Milwaukee County Transit System',
    location: 'Wisconsin',
    sourceName: 'BidNet Direct',
    ref: 'RFP-26-005-BA-C',
    posted: '2026-07-03',
    due: null,
    value: null,
    currency: 'USD',
    locale: 'en-US',
    tags: ['staffing', 'it staffing', 'recruitment', 'direct hire'],
  },
  {
    id: 'es-data-governance',
    type: 'Tender',
    title: 'Services Associated With Data Governance And Data Analytics Factory',
    buyer: 'Spanish contracting authority',
    location: 'Spain',
    sourceName: 'TED — Tenders Electronic Daily',
    ref: null,
    posted: '2026-11-04',
    due: '2026-11-19',
    value: null,
    currency: 'EUR',
    locale: 'en-IE',
    tags: ['data', 'data governance', 'analytics', 'data engineering'],
  },
  {
    id: 'audit-analytics-sw',
    type: 'Tender',
    title: 'Supply of Audit, Risk and Compliance Related and Data Analytics Software',
    buyer: 'Public contracting authority',
    location: 'European Union',
    sourceName: 'TED — Tenders Electronic Daily',
    ref: null,
    posted: '2026-11-04',
    due: '2026-12-06',
    value: null,
    currency: 'EUR',
    locale: 'en-IE',
    tags: ['analytics', 'data', 'software', 'compliance'],
  },
  {
    id: 'valencia-oracle',
    type: 'Tender',
    title: 'Oracle Analytics and Data Integrator Licences',
    buyer: 'Empresa Municipal de Transports de València',
    location: 'Valencia, Spain',
    sourceName: 'TED — Tenders Electronic Daily',
    ref: null,
    posted: '2026-11-19',
    due: '2026-12-03',
    value: null,
    currency: 'EUR',
    locale: 'en-IE',
    tags: ['analytics', 'data', 'data integration', 'oracle', 'etl'],
  },
];

const matchesKeyword = (row, kw) => {
  const k = kw.trim().toLowerCase();
  if (!k) return false;
  if (row.title.toLowerCase().includes(k)) return true;
  return row.tags.some((t) => t.includes(k) || k.includes(t));
};

/** Days until a deadline; null when the notice has no published closing date. */
const daysUntil = (iso) =>
  iso ? Math.ceil((new Date(`${iso}T23:59:59`).getTime() - Date.now()) / 864e5) : null;

/** Still open first, undated next, already closed last. */
const openRank = (row) => {
  const d = daysUntil(row.due);
  if (d === null) return 1;
  return d < 0 ? 2 : 0;
};

function buildResults(keywords, sourceIds, max = 12) {
  if (!keywords.length || !sourceIds.length) return [];
  const buckets = new Map(keywords.map((k) => [k, []]));

  /* 1 · real listings that match a keyword */
  SEED_RESULTS.forEach((row) => {
    const hit = keywords.find((kw) => matchesKeyword(row, kw));
    if (!hit) return;
    const seed = hash(row.id + hit);
    buckets.get(hit).push({ ...row, keyword: hit, match: 74 + (seed % 26), sample: false });
  });

  /* 2 · generated rows so every keyword comes back with something */
  keywords.forEach((kw, ki) => {
    const bucket = buckets.get(kw);
    const want = Math.min(sourceIds.length, bucket.length ? 1 : 3);
    for (let i = 0; i < want; i += 1) {
      const srcId = sourceIds[(ki + i * 2) % sourceIds.length];
      const src = SOURCE_BY_ID[srcId];
      const meta = BUYERS[GROUP_BY_ID[srcId]] ?? BUYERS['Government · US Federal'];
      const seed = hash(`${kw}|${srcId}|${i}`);
      const program = PROGRAMS[(seed >>> 3) % PROGRAMS.length];
      const dueIn = 6 + (seed % 48);
      bucket.push({
        id: `gen-${srcId}-${ki}-${i}`,
        type: DOC_TYPES[(seed >>> 9) % DOC_TYPES.length],
        title: TITLE_TEMPLATES[seed % TITLE_TEMPLATES.length](kw, program),
        buyer: meta.orgs[(seed >>> 6) % meta.orgs.length],
        location: meta.loc,
        sourceName: src?.name ?? srcId,
        ref: null,
        posted: null,
        due: new Date(Date.now() + dueIn * 864e5).toISOString().slice(0, 10),
        value: ((seed % 90) + 10) * 10000 * (meta.cur === 'INR' ? 80 : 1),
        currency: meta.cur,
        locale: meta.locale,
        keyword: kw,
        match: 71 + (seed % 24),
        sample: true,
        // reserved example.gov / 555-01xx so filler contacts can never be
        // mistaken for a real buyer's details
        contactName: 'Contracting office',
        email: `procurement@${srcId}.example.gov`,
        phone: seed % 3 ? `+1 555-01${String(10 + (seed % 90)).slice(0, 2)}` : null,
      });
    }
  });

  /* 3 · best of each keyword first, round-robin so none gets crowded out */
  buckets.forEach((b) => b.sort((a, c) => openRank(a) - openRank(c) || c.match - a.match));
  const out = [];
  for (let i = 0; out.length < max; i += 1) {
    let added = false;
    for (const kw of keywords) {
      const row = buckets.get(kw)[i];
      if (!row) continue;
      out.push(row);
      added = true;
      if (out.length >= max) break;
    }
    if (!added) break;
  }
  return out;
}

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
/** The listings the page opens with, before any search has run. */
function initialRequests() {
  return SEED_RESULTS.map((row) => ({
    ...row,
    keyword: row.tags?.[0] ?? '',
    match: 74 + (hash(row.id) % 26),
    sample: false,
  }));
}

const PILL = { display: 'inline-block', padding: '2px 9px', borderRadius: 6, fontSize: 12, fontWeight: 600, whiteSpace: 'nowrap' };
const DUE_TONE = {
  ok: { color: '#047857', background: '#ECFDF3' },
  soon: { color: '#B45309', background: '#FFFBEB' },
  closed: { color: '#64748B', background: '#F1F5F9' },
  tbc: { color: '#64748B', background: '#F8FAFC' },
};

function dueBadge(row) {
  const left = daysUntil(row.due);
  if (left === null) return { tone: 'tbc', text: 'TBC' };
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
      <td className="ha-td"><span style={{ ...PILL, ...matchTone(row.match) }}>{row.match}%</span></td>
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
  const [keywords, setKeywords] = useState([]);
  const [draft, setDraft] = useState('');
  const [kwFocus, setKwFocus] = useState(false);
  const kwInputRef = useRef(null);

  /* connections */
  const [selected, setSelected] = useState(['sam-gov', 'ted-eu']);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);
  const selRef = useRef(null);
  const listRef = useRef(null);
  const searchRef = useRef(null);

  /* results + run timer */
  const [view, setView] = useState('results'); // results (landing list) | search (new request)
  const [phase, setPhase] = useState('done'); // idle | loading | done
  const [results, setResults] = useState(initialRequests);
  const [sortBy, setSortBy] = useState('match'); // match | due
  const [fSources, setFSources] = useState([]);
  const [fKinds, setFKinds] = useState([]);
  const [fKeywords, setFKeywords] = useState([]);
  const [fDue, setFDue] = useState('any');
  const [fContact, setFContact] = useState('any');
  const [openFacet, setOpenFacet] = useState(null);
  const [elapsed, setElapsed] = useState(0);
  const [runMs, setRunMs] = useState(0);
  const [runPlan, setRunPlan] = useState({ sources: 0, duration: 1 });
  const tickRef = useRef(null);
  const runToken = useRef(0);
  const running = phase === 'loading';

  /* ---- keyword helpers ---- */
  const addKeywords = (raw) => {
    const parts = String(raw)
      .split(/[,\n;\t]/)
      .map((p) => p.trim())
      .filter(Boolean);
    if (!parts.length) return;
    setKeywords((prev) => {
      const next = [...prev];
      const seen = new Set(next.map((k) => k.toLowerCase()));
      for (const p of parts) {
        const key = p.toLowerCase();
        if (seen.has(key) || next.length >= MAX_KEYWORDS) continue;
        seen.add(key);
        next.push(p);
      }
      return next;
    });
    setDraft('');
  };

  const removeKeyword = (i) => setKeywords((prev) => prev.filter((_, idx) => idx !== i));

  const onKwKeyDown = (e) => {
    if (e.key === 'Enter' || e.key === ',' || e.key === 'Tab') {
      if (!draft.trim()) return;
      e.preventDefault();
      addKeywords(draft);
    } else if (e.key === 'Backspace' && !draft && keywords.length) {
      e.preventDefault();
      removeKeyword(keywords.length - 1);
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
    return SOURCE_GROUPS.map((g) => {
      // Match the region/category only, not the "Government ·" prefix, so that
      // searching "gov" hits GovTribe and sam.gov rather than every gov group.
      const scope = g.group.split('·').pop().trim().toLowerCase();
      return {
        group: g.group,
        items: q
          ? g.items.filter(
              (s) =>
                s.name.toLowerCase().includes(q) ||
                s.domain.toLowerCase().includes(q) ||
                scope.includes(q)
            )
          : g.items,
      };
    }).filter((g) => g.items.length);
  }, [query]);

  const flatItems = useMemo(() => filteredGroups.flatMap((g) => g.items), [filteredGroups]);

  useEffect(() => setActiveIdx(0), [query]);

  const toggleSource = (id) =>
    setSelected((prev) => (prev.includes(id) ? prev.filter((s) => s !== id) : [...prev, id]));

  const toggleGroup = (items) => {
    const ids = items.map((i) => i.id);
    const allOn = ids.every((id) => selected.includes(id));
    setSelected((prev) =>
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
  const liveCount = selected.filter((id) => SOURCE_BY_ID[id]?.connected).length;
  const needsSetup = selected.length - liveCount;
  const ready = keywords.length > 0 && selected.length > 0;

  const reset = () => {
    setKeywords([]);
    setDraft('');
    setSelected([]);
    setQuery('');
  };

  const runSearch = async () => {
    if (!ready || running) return;
    const payload = { keywords, sources: selected };

    // hand off to the host router when one is wired up, otherwise show the
    // results view below
    // TODO: API — POST /harvest/rfp/search, then push /requests/{runId}
    if (onSearch) {
      const handled = onSearch(payload);
      if (handled === true) return;
    }

    // the run takes longer the more sources are in play
    const duration = Math.min(6000, 900 + 450 * selected.length);
    const started = Date.now();
    const token = runToken.current + 1;
    runToken.current = token;

    setRunPlan({ sources: selected.length, duration });
    setElapsed(0);
    clearFilters();
    setOpen(false);
    setPhase('loading');
    setView('results');

    clearInterval(tickRef.current);
    tickRef.current = setInterval(() => setElapsed(Date.now() - started), 90);

    try {
      // Drive the bar off real per-source progress once the endpoint streams it.
      await new Promise((r) => setTimeout(r, duration));
      if (runToken.current !== token) return; // backed out mid-run
      const found = buildResults(keywords, selected);
      const ids = new Set(found.map((r) => r.id));
      setResults((prev) => [...found, ...prev.filter((r) => !ids.has(r.id))]);
    } finally {
      if (runToken.current === token) {
        clearInterval(tickRef.current);
        setRunMs(Date.now() - started);
        setPhase('done');
      }
    }
  };

  /* "Add" opens the request form; cancelling a run keeps the list as it was */
  const openNewRequest = () => {
    if (running) cancelRun();
    setView('search');
  };
  const cancelRun = () => {
    runToken.current += 1;
    clearInterval(tickRef.current);
    setPhase('done');
  };

  useEffect(() => () => clearInterval(tickRef.current), []);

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

  /* run progress */
  const pct = running ? Math.min(99, (elapsed / runPlan.duration) * 100) : 100;
  const scanIdx = Math.min(selected.length - 1, Math.floor((pct / 100) * selected.length));
  const scanningName = SOURCE_BY_ID[selected[scanIdx]]?.name;
  // 1-based: the source being worked on right now
  const scanned = running ? Math.min(runPlan.sources, scanIdx + 1) : runPlan.sources;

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
                ? `Running search across ${runPlan.sources} source${runPlan.sources === 1 ? '' : 's'}…`
                : `${results.length} business request${results.length === 1 ? '' : 's'} · ${allOpen} still open`}
            </p>
          </div>
          <div className="ha-pagehead-actions">
            {running && (
              <button type="button" className="ha-btn ha-btn-secondary" onClick={cancelRun}
                style={{ height: 34, padding: '0 14px' }}>
                <X size={14} /> Cancel run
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
                {scanned} of {runPlan.sources} sources · {keywords.join(', ')}
              </div>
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
                  {running && [0, 1, 2].map((i) => <SkeletonTr key={i} cols={COLS} />)}
                  {!running && sorted.length === 0 && (
                    <tr><td className="ha-td" colSpan={COLS} style={{ textAlign: 'center', padding: '56px 16px', color: T.muted }}>
                      <Inbox size={30} color={T.primary} style={{ opacity: 0.5 }} />
                      <div style={{ margin: '10px 0 4px', fontWeight: 600, color: T.text, fontSize: 15 }}>
                        {filterCount ? 'No requests match these filters' : 'No business requests yet'}
                      </div>
                      {filterCount
                        ? <button type="button" className="rfpd-fclear" onClick={clearFilters}>Clear filters</button>
                        : <div style={{ fontSize: 13 }}>Click Add to search RFP sources by keyword.</div>}
                    </td></tr>
                  )}
                  {sorted.map((row) => (
                    // TODO: API — route to the request detail page
                    <RequestTr key={row.id} row={row} onOpen={onOpenRequest} />
                  ))}
                </tbody>
              </table>
            </div>
          </div>
          {!running && runMs > 0 && (
            <div style={{ fontSize: 12, color: T.muted }}>Last search found results in {fmtSecs(runMs)}.</div>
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
              <span className="rfpd-count">
                {keywords.length}/{MAX_KEYWORDS}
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
              {keywords.map((kw, i) => (
                <span className="rfpd-chip" key={`${kw}-${i}`}>
                  <span>{kw}</span>
                  <button
                    type="button"
                    className="rfpd-chip-x"
                    aria-label={`Remove ${kw}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      removeKeyword(i);
                    }}
                  >
                    <X size={11} strokeWidth={2.6} />
                  </button>
                </span>
              ))}

              <input
                ref={kwInputRef}
                className="rfpd-kwinput"
                value={draft}
                placeholder={keywords.length ? 'Add another…' : 'e.g. data engineering, staffing'}
                aria-label="Add a keyword"
                disabled={keywords.length >= MAX_KEYWORDS}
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
                  disabled={keywords.length >= MAX_KEYWORDS}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => addKeywords(draft)}
                >
                  <Plus size={12} strokeWidth={2.6} />
                  Add
                </button>
              )}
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
                              >
                                <span className="rfpd-box">
                                  {on && <Check size={11} strokeWidth={3.2} />}
                                </span>
                                <span className="rfpd-opt-main">
                                  <span className="rfpd-opt-name">{s.name}</span>
                                  <span className="rfpd-opt-dom">{s.domain}</span>
                                </span>
                                <span className="rfpd-status">
                                  <span className={`rfpd-dot${s.connected ? ' is-live' : ''}`} />
                                  {s.connected ? 'Connected' : 'Setup'}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      );
                    })}
                  </div>

                  <div className="rfpd-panelft">
                    {ALL_SOURCES.length} sources available
                    <button
                      type="button"
                      className="rfpd-linkbtn"
                      disabled={!selected.length}
                      onClick={() => setSelected([])}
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
                  const s = SOURCE_BY_ID[id];
                  if (!s) return null;
                  return (
                    <span className="rfpd-schip" key={id}>
                      <span className={`rfpd-dot${s.connected ? ' is-live' : ''}`} />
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
            {needsSetup > 0 && (
              <span className="rfpd-warn">
                <AlertCircle size={14} strokeWidth={2.2} />
                {needsSetup} source{needsSetup > 1 ? 's need' : ' needs'} setup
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
              disabled={!keywords.length && !selected.length}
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
