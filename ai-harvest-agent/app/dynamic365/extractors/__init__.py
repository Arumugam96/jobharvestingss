"""Registry: source `type` in sources.yaml -> extractor function."""
from dataclasses import dataclass

from app.dynamic365.extractors.base import Extractor


@dataclass(frozen=True)
class SourceType:
    extractor: Extractor
    prefetch: bool = True  # False: the extractor fetches the URL itself


def registry() -> dict[str, SourceType]:
    from app.dynamic365 import sam, web
    from app.dynamic365.extractors import forum, market, news_et, uk_tender

    return {
        # SAM.gov notices: built from the API record the search returned (sam.py), no page fetch.
        "us_sam": SourceType(sam.extract_sam_notice, prefetch=False),
        # Pages found by web search (web.py); one extractor, the lead type is in spec.hint.
        "web_tender": SourceType(web.extract_web_lead),
        "web_request": SourceType(web.extract_web_lead),
        "web_news": SourceType(web.extract_web_lead),
        "web_page": SourceType(web.extract_search_result, prefetch=False),  # saved from the search result
        # Fetches its own listing over plain HTTP (browser only as a fallback).
        "et_news": SourceType(news_et.extract_et_topic, prefetch=False),
        "uk_tender_fts": SourceType(uk_tender.extract_find_tender),
        "uk_tender_cf": SourceType(uk_tender.extract_contracts_finder),
        "uk_tender_attachment": SourceType(uk_tender.extract_attachment, prefetch=False),
        "uae_tender_listing": SourceType(market.extract_tender_listing),
        "news": SourceType(market.extract_news),
        "competitor": SourceType(market.extract_competitor),
        "forum_post": SourceType(forum.extract_forum_post),
    }
