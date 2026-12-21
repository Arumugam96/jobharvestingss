"""Thin wrapper around Crawl4AI shared by all extractors.

Crawling goes through Crawl4AI's UndetectedAdapter (patchright, a patched Playwright that
hides automation fingerprints) rather than stealth mode (`enable_stealth`, which only
injects playwright-stealth scripts). patchright is pinned to the same 1.49 line as the main
app's Playwright, so both drive the one Chromium build already installed in the image.
The browser lives only for the duration of an ingest run.
"""
import os
from dataclasses import dataclass, field
from typing import Any

# crawl4ai prints a hosted-service advert on import unless this is set.
os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")

from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig, UndetectedAdapter
from crawl4ai.async_crawler_strategy import AsyncPlaywrightCrawlerStrategy
from crawl4ai.async_dispatcher import SemaphoreDispatcher

from app.dynamic365.config import get_settings


@dataclass
class Page:
    url: str
    ok: bool
    status_code: int | None
    markdown: str = ""
    html: str = ""
    error: str | None = None
    downloads: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def browser_config(accept_downloads: bool = False, downloads_path: str | None = None) -> BrowserConfig:
    return BrowserConfig(
        headless=True,
        verbose=False,
        accept_downloads=accept_downloads,
        downloads_path=downloads_path,
        enable_stealth=False,  # the undetected adapter replaces stealth mode; don't stack both
    )


class Patchright149Adapter(UndetectedAdapter):
    """crawl4ai's UndetectedAdapter for patchright 1.49.

    crawl4ai 0.9.5 calls `page.evaluate(..., isolated_context=...)`, a keyword patchright only
    added in 1.51 — which ships a newer Chromium than the main app's Playwright 1.49. On 1.49
    that keyword makes EVERY evaluate fail (js_code, the attachment download, console capture).
    Same calls without the keyword; patchright's driver-level undetected patches still apply.
    """

    async def evaluate(self, page: Any, expression: str, arg: Any = None) -> Any:
        if arg is not None:
            return await page.evaluate(expression, arg)
        return await page.evaluate(expression)

    async def retrieve_console_messages(self, page: Any) -> list[dict]:
        messages: list[dict] = []
        try:
            for var in ("__capturedConsole", "__capturedErrors"):
                messages.extend(await page.evaluate(
                    f"() => {{ const m = window.{var} || []; window.{var} = []; return m; }}"
                ) or [])
        except Exception:
            return messages
        for msg in messages:
            if isinstance(msg.get("timestamp"), (int, float)):
                msg["timestamp"] = msg["timestamp"] / 1000.0
        return messages


def make_crawler(config: BrowserConfig | None = None) -> AsyncWebCrawler:
    """`async with make_crawler() as crawler:` — an AsyncWebCrawler on the undetected adapter."""
    config = config or browser_config()
    strategy = AsyncPlaywrightCrawlerStrategy(browser_config=config, browser_adapter=Patchright149Adapter())
    return AsyncWebCrawler(crawler_strategy=strategy, config=config)


def run_config(fresh: bool = False, **overrides: Any) -> CrawlerRunConfig:
    s = get_settings()
    params: dict[str, Any] = dict(
        cache_mode=CacheMode.BYPASS if fresh else CacheMode.ENABLED,
        page_timeout=s.crawl_page_timeout_ms,
        wait_until="domcontentloaded",
        delay_before_return_html=2.0,
        # True caused intermittent "page is navigating" failures on Find a Tender
        remove_overlay_elements=False,
    )
    params.update(overrides)
    return CrawlerRunConfig(**params)


def _to_page(r: Any) -> Page:
    md = ""
    if r.markdown is not None:
        md = getattr(r.markdown, "raw_markdown", None) or str(r.markdown)
    return Page(
        url=r.url,
        ok=bool(r.success),
        status_code=r.status_code,
        markdown=md or "",
        html=r.cleaned_html or r.html or "",
        error=r.error_message or None,
        downloads=list(r.downloaded_files or []),
        metadata=dict(r.metadata or {}),
    )


async def crawl_many(crawler: AsyncWebCrawler, urls: list[str], fresh: bool = False) -> dict[str, Page]:
    """Crawl URLs concurrently; returns pages keyed by the *requested* URL."""
    if not urls:
        return {}
    # Unbounded concurrency made every page time out in testing; keep a few browser tabs at once.
    dispatcher = SemaphoreDispatcher(semaphore_count=3)
    results = await crawler.arun_many(urls, config=run_config(fresh=fresh), dispatcher=dispatcher)
    # arun_many can return results in completion order, so key by the result's URL
    by_url = {r.url: _to_page(r) for r in results}
    pages: dict[str, Page] = {}
    for u in urls:
        page = by_url.get(u)
        # One sequential retry for anything missing or failed (except deliberate bot blocks)
        if page is None or (not page.ok and "anti-bot" not in (page.error or "")):
            page = await crawl_one(crawler, u, fresh=fresh)
        pages[u] = page
    return pages


def short_error(err: str | None, status: int | None = None) -> str:
    """Crawl4AI errors include multi-line tracebacks; keep the meaningful line."""
    if not err:
        return f"HTTP {status}" if status else "unknown error"
    if "Timeout" in err and "exceeded" in err:
        return "page load timed out"
    for line in err.splitlines():
        line = line.strip()
        if line and not line.startswith(("Unexpected error in", "Code context")):
            return line[:300]
    return err.strip().splitlines()[0][:300]


async def crawl_one(crawler: AsyncWebCrawler, url: str, fresh: bool = False, **overrides: Any) -> Page:
    r = await crawler.arun(url, config=run_config(fresh=fresh, **overrides))
    return _to_page(r)
