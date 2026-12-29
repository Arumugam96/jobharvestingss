"""Settings for the Dynamics 365 lead radar (RFP Discovery page).

Part of the main API process. Every variable is prefixed `D365_` and read from the same
ai-harvest-agent/.env. The database is the main app's (PostgreSQL); the optional LLM step
uses the main app's configured provider (LLMService).
"""
from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_DIR = Path(__file__).resolve().parent
# ai-harvest-agent/ (repo) or /app (container)
SERVICE_ROOT = PACKAGE_DIR.parent.parent
# The one bind-mounted data directory (ai-harvest-agent/data -> /app/data), in its own sub-folder.
DATA_DIR = SERVICE_ROOT / "data" / "dynamic365"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="D365_", env_file=SERVICE_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    llm_enabled: bool = True
    llm_max_input_chars: int = 20_000
    sources_file: Path = PACKAGE_DIR / "sources.yaml"
    downloads_dir: Path = DATA_DIR / "downloads"
    http_user_agent: str = "contact-sourcing-demo/0.1"
    crawl_page_timeout_ms: int = 60_000
    # Upper bound for extracting ONE source (follow-up fetches, PDF parsing, optional LLM).
    # A source that exceeds it is logged as failed and the run moves on. Kept above the
    # LLM's 5-minute response timeout so page fetches + a slow LLM reply still fit.
    source_timeout_s: int = 420
    # Days ahead of a contract end/renewal date that we treat as "in window"
    renewal_window_days: int = 365
    # RFP Discovery lists only live, biddable tenders. Find a Tender notice codes that count as
    # live (UK4 = Tender notice); every other code (UK1-3 planning, UK5+ award/contract/
    # termination) is hidden. Env: D365_LIVE_FTS_NOTICE_CODES='["UK4"]'
    live_fts_notice_codes: list[str] = ["UK4"]
    # Keyword search (RFP Discovery "Run search"): at most this many results are read per
    # keyword per site, and tender searches only look at notices published this recently.
    search_max_results: int = 10
    search_published_days: int = 7
    # Page load / results wait for the browser-driven searches (Find a Tender, forum).
    search_timeout_ms: int = 45_000
    # Web search (LangSearch, the "web-search" channel). The key is read from LANGSEARCH_API_KEY
    # (or D365_LANGSEARCH_API_KEY) and only ever sent in LangSearch's Authorization header.
    langsearch_api_key: str = Field(
        default="", validation_alias=AliasChoices("D365_LANGSEARCH_API_KEY", "LANGSEARCH_API_KEY")
    )
    # SAM.gov (the "sam-gov" channel): the public API key from SAM.gov Account Details, read from
    # SAM_API_KEY (or D365_SAM_API_KEY). SAM.gov takes it as a query parameter, so sam.py redacts
    # it from every log line and error message.
    sam_api_key: str = Field(default="", validation_alias=AliasChoices("SAM_API_KEY"))
    # Web buyer requests and news older than this (by the date on the page) are dropped; web
    # tenders are kept only while their closing date is still ahead.
    web_lead_max_age_days: int = 90

@lru_cache
def get_settings() -> Settings:
    return Settings()
