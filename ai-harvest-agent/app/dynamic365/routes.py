"""
Dynamics 365 lead radar routes (RFP Discovery page, harvest-agent/src/pages/RFPDiscovery.jsx).

Mounted by app/main.py with the session-auth dependency, under /dynamic365/ (sub-paths
only; the SPA page is /dynamic-360). nginx forwards /dynamic365/ via its API allowlist.

Page endpoints
──────────────
GET  /dynamic365/connections        channels for the Connections picker
GET  /dynamic365/requests           leads as table rows (?keywords=&sources=&also=)
POST /dynamic365/runs               start a background keyword search {keywords, optional_keywords, sources}
GET  /dynamic365/runs[/{id}]        poll runs
POST /dynamic365/leads/{kind}/{id}/outreach   draft a first email

Plus the original lead-radar API: /health, /sources (the search URLs), /web-domains (what
web search learned), /tenders, /radar, /signals, /leads, /campaigns/uae-einvoicing, /crawl-log.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.dynamic365 import discovery, outreach, web
from app.dynamic365.config import get_settings
from app.dynamic365.db import get_session
from app.dynamic365.models import CrawlLog, Signal, Tender
from app.dynamic365.scoring import score_signal, score_tender
from app.dynamic365.search import load_searches, searchable

router = APIRouter(prefix="/dynamic365", tags=["Dynamics 365"])

Window = Literal["open_now", "in_window", "later", "expired", "unknown"]


def _tender_out(t: Tender, today: date | None = None) -> dict[str, Any]:
    sc = score_tender(t, today)
    d = t.model_dump(exclude={"raw"})
    d.update(score=sc.score, window=sc.window, reasons=sc.reasons, lead_kind="tender")
    return d


def _signal_out(s: Signal, today: date | None = None) -> dict[str, Any]:
    sc = score_signal(s, today)
    d = s.model_dump(exclude={"raw"})
    d.update(score=sc.score, reasons=sc.reasons, lead_kind="signal")
    return d


# --------------------------------------------------------------------------- RFP Discovery page


class RunRequest(BaseModel):
    keywords: list[str] = Field(default_factory=list, max_length=25, description="Starred: a lead must mention one")
    optional_keywords: list[str] = Field(
        default_factory=list, max_length=25,
        description="Unstarred: also searched, paired with a starred keyword; never required. "
                    "At most 25 keywords in all.",
    )
    sources: list[str] = Field(..., min_length=1, description="Channel ids from GET /connections")
    fresh: bool = Field(True, description="Bypass the Crawl4AI cache so every run re-fetches the pages")
    locations: list[str] | None = Field(
        None, max_length=10,
        description="Web search: locations added to its phrasings. Omitted = the configured default "
                    "(United Arab Emirates); [] = search without a location.",
    )


@router.get("/connections", summary="Channels for the Connections picker")
async def connections() -> list[dict[str, Any]]:
    return await discovery.connections()


@router.post("/runs", status_code=202, summary="Start a background search run")
async def start_run(body: RunRequest) -> dict[str, Any]:
    # async on purpose: start_run schedules an asyncio task, which needs the running loop.
    try:
        run = discovery.start_run(
            [k.strip() for k in body.keywords if k.strip()], body.sources, body.fresh,
            [loc.strip() for loc in body.locations if loc.strip()] if body.locations is not None else None,
            body.optional_keywords,
        )
    except discovery.RunBusy as e:
        raise HTTPException(409, jsonable_encoder({"message": str(e), "run": e.run.out()})) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return run.out()


@router.get("/runs", summary="Recent runs, newest first")
async def list_runs() -> list[dict[str, Any]]:
    return [r.out() for r in discovery.list_runs()]


@router.get("/runs/{run_id}", summary="Poll one run")
async def get_run(run_id: str) -> dict[str, Any]:
    run = discovery.get_run(run_id)
    if not run:
        raise HTTPException(404, "run not found (runs are kept in memory and reset on restart)")
    return run.out()


@router.get("/requests", summary="Leads as RFP Discovery table rows")
async def list_requests(
    keywords: list[str] = Query(default_factory=list, description="Only rows matching one of these"),
    sources: list[str] = Query(default_factory=list, description="Only rows from these channel ids"),
    also: list[str] = Query(
        default_factory=list,
        max_length=25,
        description="Unstarred keywords: never filter rows, only tag each with the ones it mentions",
    ),
) -> list[dict[str, Any]]:
    try:
        return await discovery.requests(keywords, sources or None, also)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


# --------------------------------------------------------------------------- lead-radar API


@router.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "llm_enabled": get_settings().llm_enabled}


@router.get("/web-domains", summary="What web search learned: seller domains it skips, sites that gave leads")
async def web_domains() -> list[dict[str, Any]]:
    return await web.list_domains()


@router.get("/sources", summary="The site searches run for each keyword (sources.yaml)")
async def sources() -> list[dict[str, Any]]:
    return [
        {"channel": cid, "url": entry["url"], "method": entry.get("method"), "searchable": searchable(cid)}
        for cid, entry in load_searches().items()
    ]


@router.get("/tenders")
async def list_tenders(
    campaign: str | None = None,
    country: str | None = None,
    window: Window | None = None,
    renewal_before: date | None = None,
    min_score: int = 0,
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    q = select(Tender)
    if campaign:
        q = q.where(Tender.campaign == campaign)
    if country:
        q = q.where(Tender.country == country)
    if renewal_before:
        q = q.where(Tender.renewal_date <= renewal_before)
    rows = [_tender_out(t) for t in (await session.exec(q)).all()]
    rows = [r for r in rows if r["score"] >= min_score and (window is None or r["window"] == window)]
    return sorted(rows, key=lambda r: r["score"], reverse=True)


@router.get("/tenders/{tender_id}")
async def get_tender(
    tender_id: int, include_raw: bool = False, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    t = await session.get(Tender, tender_id)
    if not t:
        raise HTTPException(404, "tender not found")
    out = _tender_out(t)
    if include_raw:
        out["raw"] = t.raw
    return out


@router.get("/radar", summary="Renewal timeline grouped by quarter")
async def radar(campaign: str = "uk_renewal", session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    undated = []
    for t in (await session.exec(select(Tender).where(Tender.campaign == campaign))).all():
        item = _tender_out(t)
        brief = {k: item[k] for k in ("id", "title", "buyer_name", "renewal_date", "tender_deadline",
                                       "window", "score", "service_type", "value_amount", "value_currency")}
        if t.renewal_date:
            key = f"{t.renewal_date.year}-Q{(t.renewal_date.month - 1) // 3 + 1}"
            buckets.setdefault(key, []).append(brief)
        else:
            undated.append(brief)
    timeline = [{"quarter": k, "items": sorted(v, key=lambda x: x["renewal_date"])} for k, v in sorted(buckets.items())]
    return {"today": date.today(), "timeline": timeline, "undated": undated}


@router.get("/signals")
async def list_signals(
    campaign: str | None = None,
    kind: str | None = None,
    intent: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    q = select(Signal)
    if campaign:
        q = q.where(Signal.campaign == campaign)
    if kind:
        q = q.where(Signal.kind == kind)
    if intent:
        q = q.where(Signal.intent == intent)
    return sorted((_signal_out(s) for s in (await session.exec(q)).all()), key=lambda r: r["score"], reverse=True)


@router.get("/leads", summary="All tenders and signals, scored and ranked")
async def leads(
    campaign: str | None = None, min_score: int = 0, session: AsyncSession = Depends(get_session)
) -> list[dict[str, Any]]:
    tq, sq = select(Tender), select(Signal)
    if campaign:
        tq, sq = tq.where(Tender.campaign == campaign), sq.where(Signal.campaign == campaign)
    rows = [_tender_out(t) for t in (await session.exec(tq)).all()]
    rows += [_signal_out(s) for s in (await session.exec(sq)).all()]
    rows = [r for r in rows if r["score"] >= min_score]
    return sorted(rows, key=lambda r: r["score"], reverse=True)


@router.get("/campaigns/uae-einvoicing", summary="Everything for the UAE e-invoicing play")
async def uae_campaign(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    tenders = (await session.exec(select(Tender).where(Tender.campaign == "uae_einvoicing"))).all()
    signals = (await session.exec(select(Signal).where(Signal.campaign == "uae_einvoicing"))).all()
    deadlines = sorted(
        {(d.get("date"), d.get("label")) for s in signals for d in s.deadlines if d.get("date")},
        key=lambda x: x[0],
    )
    return {
        "mandate_deadlines": [{"date": d, "label": lbl} for d, lbl in deadlines],
        "tenders": sorted((_tender_out(t) for t in tenders), key=lambda r: r["score"], reverse=True),
        "competitors": [_signal_out(s) for s in signals if s.kind == "competitor"],
        "news": [_signal_out(s) for s in signals if s.kind == "news"],
    }


@router.post("/leads/{lead_kind}/{lead_id}/outreach", response_model=outreach.OutreachDraft)
async def outreach_draft(
    lead_kind: Literal["tender", "signal"], lead_id: int, session: AsyncSession = Depends(get_session)
) -> outreach.OutreachDraft:
    if lead_kind == "tender":
        t = await session.get(Tender, lead_id)
        if not t:
            raise HTTPException(404, "tender not found")
        return await outreach.draft_for_tender(t, score_tender(t))
    s = await session.get(Signal, lead_id)
    if not s:
        raise HTTPException(404, "signal not found")
    return await outreach.draft_for_signal(s, score_signal(s))


@router.get("/crawl-log")
async def crawl_log(limit: int = 50, session: AsyncSession = Depends(get_session)) -> list[CrawlLog]:
    return list((await session.exec(select(CrawlLog).order_by(col(CrawlLog.ran_at).desc()).limit(limit))).all())
