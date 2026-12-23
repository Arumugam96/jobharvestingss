"""Shared pytest fixtures.

Imports are kept inside fixture bodies so that test files that don't need
the database / legacy agents can be collected without installing Celery,
SQLAlchemy, or Playwright browser binaries.
"""
from __future__ import annotations

import pytest
import pytest_asyncio


# ── No real LLM calls from the Naukri harvester in tests ──────────────────────

@pytest.fixture(autouse=True)
def _no_local_llm_retry_waits(monkeypatch):
    """The local LLM retries transient failures after 10s/30s waits — keep the same
    number of attempts in tests but skip the real sleeping."""
    import app.services.llm_service as llm_service

    monkeypatch.setattr(llm_service, "_LOCAL_RETRY_WAITS_S", (0.0, 0.0))


@pytest.fixture(autouse=True)
def _login_required_state_isolated(monkeypatch, tmp_path):
    """The global login-needed registry persists to data/sessions/login_required.json
    — the real (bind-mounted) data dir. Any test path that raises a request (e.g.
    an orchestrator recruiter-mode precheck fake) must not leak a banner into the
    running app, so every test gets its own state file."""
    import app.services.login_required as lr

    monkeypatch.setattr(lr, "STATE_PATH", tmp_path / "login_required.json")


@pytest.fixture(autouse=True)
def _naukri_llm_enrichment_off(monkeypatch):
    """Naukri LLM enrichment defaults ON in settings and would reach whatever
    provider the developer's .env configures. Tests that exercise it inject a
    fake LLM and switch the flags back on explicitly."""
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "naukri_llm_contact_extraction", False)
    monkeypatch.setattr(settings, "naukri_llm_description_restructure", False)


@pytest.fixture(autouse=True)
def _company_llm_classify_off(monkeypatch):
    """The Ambiguous-company LLM check defaults ON and would reach whatever provider
    the developer's .env configures. Tests that exercise it pass a fake LLM and
    switch it back on explicitly."""
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "company_llm_classify_enabled", False)


@pytest.fixture(autouse=True)
def _outreach_sender_override_off(monkeypatch):
    """ACTIVE_SENDER_EMAIL is a deploy-time choice (whose name signs every outreach
    email). Tests assert identities derived from the per-send address, so it is
    cleared here; tests of the override set it explicitly."""
    from app.prompts import outreach_prompts

    monkeypatch.setattr(outreach_prompts, "ACTIVE_SENDER_EMAIL", "")


@pytest.fixture(autouse=True)
def _otp_ip_throttles_reset():
    """The per-IP OTP throttles are process-wide in-memory state; every test client
    shares one IP ("testclient"), so reset them around each test to keep tests
    independent. No-op (and no import) when auth_service was never loaded."""
    import sys

    def _reset() -> None:
        mod = sys.modules.get("app.services.auth_service")
        if mod is not None:
            mod.reset_otp_ip_throttles()

    _reset()
    yield
    _reset()


# ── In-memory SQLite for tests ────────────────────────────────────────────────

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"


@pytest_asyncio.fixture(scope="session")
async def engine():
    from sqlalchemy.ext.asyncio import create_async_engine
    from app.models.harvest import Base
    import app.models.auth  # noqa: F401 — registers users / otp_verifications on Base.metadata
    import app.models.harvest_run  # noqa: F401 — registers harvest_runs / scraped_jobs / llm_calls on Base.metadata
    import app.models.recruiter  # noqa: F401 — registers recruiters (scraped_jobs.recruiter_id FK target) on Base.metadata
    import app.models.recruiter_finder  # noqa: F401 — registers recruiter_finder_usage/jobs/items on Base.metadata
    import app.models.apollo_phone  # noqa: F401 — registers apollo_phone_requests / apollo_webhook_events
    import app.models.outreach  # noqa: F401 — registers email_outreach on Base.metadata
    import app.models.resdex  # noqa: F401 — registers resdex_searches / resdex_candidates / resdex_daily_usage
    import app.models.phone_call_log  # noqa: F401 — registers phone_call_logs
    import app.models.phone_contact_flag  # noqa: F401 — registers phone_contact_flags
    import app.models.job_assignment_rotation  # noqa: F401 — registers job_assignment_rotation
    import app.models.company_override  # noqa: F401 — registers company_overrides / classification_keywords
    import app.models.job_comment  # noqa: F401 — registers job_comments
    import app.models.active_lead  # noqa: F401 — registers active_leads

    eng = create_async_engine(TEST_DB_URL, echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def db_session(engine):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
        await session.rollback()


# ── Mock services ─────────────────────────────────────────────────────────────

class MockPlaywrightService:
    async def navigate(self, url, **kwargs):
        from app.services.playwright_service import PageSnapshot
        return PageSnapshot(
            url=url,
            title="Mock Page",
            html="<html><body><h1>Test</h1></body></html>",
            text="Test",
            links=[{"text": "Link", "href": "https://example.com/page2"}],
            forms=[],
        )

    async def start(self): pass
    async def stop(self): pass


class MockLLMService:
    async def complete(self, messages, system="", tools=None):
        from unittest.mock import MagicMock
        resp = MagicMock()
        resp.stop_reason = "tool_use"
        resp.usage.input_tokens = 100
        resp.usage.output_tokens = 50
        block = MagicMock()
        block.type = "tool_use"
        block.id = "tool_123"
        block.name = "finish"
        block.input = {"data": {"items": []}, "summary": "Done"}
        resp.content = [block]
        return resp

    async def complete_text(self, prompt, system="", model=None):
        return "Mock strategy: navigate, extract, finish."

    def resolve_target(self):
        return ("claude", "mock-model")

    async def generate_text(self, prompt, system="", *, json_mode=False, model=None):
        return ("Mock generated text.", 100, 50, "claude", "mock-model")

    async def extract_json(self, content, schema_description, system="", debug_dir=None):
        return {"mock_field": "mock_value"}

    def get_tool_use(self, response):
        for block in response.content:
            if block.type == "tool_use":
                return block.id, block.name, block.input
        return None

    def get_text(self, response):
        return ""


class MockEmailSender:
    """Captures OTP emails instead of sending them, so tests can read the
    plaintext OTP that would otherwise only ever exist in the real email."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_otp(self, recipient: str, otp: str) -> None:
        self.sent.append((recipient, otp))

    @property
    def last_otp(self) -> str:
        return self.sent[-1][1]


# ── FastAPI test client ───────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def mock_email_sender():
    return MockEmailSender()


@pytest_asyncio.fixture
async def client(db_session, mock_email_sender):
    from httpx import ASGITransport, AsyncClient
    from app.core.dependencies import (
        get_db_session,
        get_email_sender,
        get_llm_service,
        get_playwright_service,
    )
    from app.main import create_app

    app = create_app()
    mock_pw = MockPlaywrightService()
    mock_llm = MockLLMService()
    app.state.playwright = mock_pw

    app.dependency_overrides[get_db_session]         = lambda: db_session
    app.dependency_overrides[get_playwright_service] = lambda: mock_pw
    app.dependency_overrides[get_llm_service]        = lambda: mock_llm
    app.dependency_overrides[get_email_sender]       = lambda: mock_email_sender

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c
