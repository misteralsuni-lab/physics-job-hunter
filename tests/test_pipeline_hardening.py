"""Comprehensive offline tests for pipeline hardening, failover, dedup, and scrapers."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from bs4 import BeautifulSoup

from src.agents import tools as agent_tools
from src.generators.cover_letter import (
    _generate_fallback_letter,
    _sanitize_profile_for_letter,
)
from src.main import (
    _acquire_pipeline_lock,
    _is_relevant,
    send_notifications,
)
from src.notify.email_sender import _build_digest_html
from src.notify.telegram import _esc, _format_curriculum, send_telegram_alert
from src.scoring.llm_scorer import (
    EASY_APPLY_BONUS,
    LLMScorer,
    ProviderConfig,
    ProviderHealth,
    ProviderRegistry,
)
from src.scrapers.base import FETCH_BACKOFF_CAP, BaseScraper
from src.scrapers.libyan_jobs import LibyanJobsScraper
from src.scrapers.linkedin import LinkedInScraper
from src.scrapers.tes import TESScraper
from src.storage.dedup_store import DedupStore, job_signature


# ---------------------------------------------------------------------------
# 1. Pre-filter word-boundary & role rules
# ---------------------------------------------------------------------------

def test_prefilter_allows_science_flexible_democratic_and_leadership():
    jobs = [
        {"title": "Physics Teacher", "subject": ["Physics", "Science"], "curriculum": ["IGCSE"]},
        {"title": "Flexible Physics Teacher", "subject": ["Physics"], "curriculum": ["A-Level"]},
        {"title": "Physics Teacher — Democratic School", "subject": ["Physics"], "curriculum": []},
        {"title": "Head of Physics", "subject": ["Physics"], "curriculum": ["IGCSE"]},
        {"title": "Physics & STEM Coordinator", "subject": ["Physics"], "curriculum": ["A-Level"]},
        {"title": "IB Physics Teacher", "subject": ["Physics"], "curriculum": ["IB"]},
    ]
    for job in jobs:
        assert _is_relevant(job) is True, f"Expected relevant: {job}"


def test_prefilter_rejects_excluded_boards_and_non_teachers():
    rejected = [
        {"title": "OCR Physics Teacher", "subject": ["Physics"], "curriculum": ["OCR"]},
        {"title": "TEKS Physics Teacher", "subject": ["Physics"], "curriculum": []},
        {"title": "Physics Technician", "subject": ["Physics"], "curriculum": []},
        {"title": "Lead Teacher of Biology", "subject": ["Biology"], "curriculum": ["IGCSE"]},
        {"title": "Director of Physics", "subject": ["Physics"], "curriculum": []},
        {"title": "Medical Physics and Clinical Support Specialist", "subject": ["Physics"], "curriculum": []},
    ]
    for job in rejected:
        assert _is_relevant(job) is False, f"Expected rejected: {job}"


# ---------------------------------------------------------------------------
# 2. Pipeline lock preserves active PID
# ---------------------------------------------------------------------------

def test_pipeline_lock_does_not_clobber_active_pid(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    lock1 = _acquire_pipeline_lock()
    assert lock1 is not None
    try:
        pid_before = Path("data/pipeline.lock").read_text(encoding="utf-8")
        assert pid_before == str(os.getpid())

        # Second concurrent attempt must fail AND leave the active PID intact.
        lock2 = _acquire_pipeline_lock()
        assert lock2 is None
        pid_after = Path("data/pipeline.lock").read_text(encoding="utf-8")
        assert pid_after == str(os.getpid())
    finally:
        import fcntl
        fcntl.flock(lock1, fcntl.LOCK_UN)
        lock1.close()

    # After release, lock can be acquired again.
    lock3 = _acquire_pipeline_lock()
    assert lock3 is not None
    lock3.close()


# ---------------------------------------------------------------------------
# 3. DedupStore: empty-school signature, UTC TTL refresh, cache preservation
# ---------------------------------------------------------------------------

def test_job_signature_empty_school_fallback_distinct():
    j1 = {"school": "", "title": "Physics Teacher", "country": "UAE", "location": "Dubai", "url": "https://a.com/1"}
    j2 = {"school": "", "title": "Physics Teacher", "country": "UAE", "location": "Dubai", "url": "https://a.com/2"}
    assert job_signature(j1) != job_signature(j2)


def test_dedup_store_signature_ttl_refresh_after_expiry(tmp_path):
    store = DedupStore(tmp_path / "dedup.db")
    try:
        sig = job_signature({"school": "Alpha", "title": "Physics Teacher", "country": "UAE"})
        old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
        store._conn.execute(
            "INSERT INTO notified_signatures (signature, first_notified, first_url) VALUES (?, ?, ?)",
            (sig, old_ts, "https://example.com/old"),
        )
        store._conn.commit()

        # Expired (>30d) -> allowed to re-alert.
        assert store.signature_notified(sig, window_days=30) is None

        # Re-recording must refresh first_notified so it suppresses again!
        store.record_signature(sig, "https://example.com/new")
        assert store.signature_notified(sig, window_days=30) == "https://example.com/new"
    finally:
        store.close()


def test_dedup_store_cache_jobs_preserves_score_and_notified(tmp_path):
    store = DedupStore(tmp_path / "dedup.db")
    try:
        job = {"url": "https://example.com/job/1", "title": "Physics Teacher"}
        store.cache_jobs([job])
        store.update_score(job["url"], 88, "great match")
        store.mark_notified([job["url"]])

        # Re-caching updated job metadata must NOT reset score or notified.
        store.cache_jobs([{**job, "salary_range": "USD 5000"}])
        assert store.get_unscored() == []
        assert store.get_scored_unnotified(min_score=50) == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. LLMScorer: ProviderHealth mkdir/UTC, Gemini 400 invalid key, cooldown, batch modifiers
# ---------------------------------------------------------------------------

def test_provider_health_creates_parent_dir_and_handles_utc(tmp_path):
    db_file = tmp_path / "nested" / "dir" / "dedup.db"
    ph = ProviderHealth(db_file)
    try:
        ph.record("gemini", "config_invalid", 400)
        assert ph.cached_verdict("gemini") == "config_invalid"
    finally:
        ph.close()


def _make_bare_scorer() -> LLMScorer:
    scorer = LLMScorer.__new__(LLMScorer)
    scorer.profile = {
        "target_subjects": ["Physics"],
        "target_curricula": ["IGCSE", "A-Level"],
        "target_countries": ["UAE"],
    }
    scorer.campaign = None
    scorer.GROQ_MODELS = ["openai/gpt-oss-120b"]
    scorer.NVIDIA_MODELS = ["nvidia/retired-model", "nvidia/backup-model"]
    scorer.OPENCODE_MODELS = ["mimo-v2.5-free", "deepseek-v4-flash-free"]
    return scorer


def test_gemini_400_api_key_invalid_is_config_invalid():
    scorer = _make_bare_scorer()
    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent")
    resp = httpx.Response(
        400,
        json={"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}},
        request=req,
    )
    with patch("src.scoring.llm_scorer.httpx.post", return_value=resp):
        verdict, status = scorer._probe_verdict("gemini", "score this")
    assert verdict == "config_invalid"
    assert status == 400


def test_nvidia_probe_chain_falls_back_on_410():
    scorer = _make_bare_scorer()
    req = httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions")
    gone_resp = httpx.Response(410, text="model retired", request=req)
    ok_resp = httpx.Response(
        200,
        json={"choices": [{"message": {"content": '{"score": 82, "reasoning": "good"}'}}]},
        request=req,
    )
    with patch("src.scoring.llm_scorer.httpx.post", side_effect=[gone_resp, ok_resp]):
        verdict, status = scorer._probe_verdict("nvidia", "score this")
    assert verdict == "ok"
    assert status is None


def test_score_puts_provider_on_cooldown_when_single_fn_returns_none():
    scorer = _make_bare_scorer()
    calls = {"primary": 0, "secondary": 0}

    def failing_primary(prompt: str):
        calls["primary"] += 1
        return None

    def working_secondary(prompt: str):
        calls["secondary"] += 1
        return {"score": 75, "reasoning": "solid fit"}

    scorer._registry = ProviderRegistry([
        ProviderConfig(name="gemini", rpm=40, single_fn=failing_primary, weight=40),
        ProviderConfig(name="nvidia", rpm=30, single_fn=working_secondary, weight=30),
    ])

    job = {"title": "Physics Teacher", "country": "UAE"}
    r1 = scorer.score(job)
    r2 = scorer.score(job)
    assert r1["score"] == 75
    assert r2["score"] == 75
    # Primary should only be called once, then cooled down for the second job!
    assert calls["primary"] == 1
    assert calls["secondary"] == 2


def test_batch_score_applies_modifiers_consistently():
    scorer = _make_bare_scorer()
    scorer._registry = ProviderRegistry([
        ProviderConfig(
            name="gemini",
            rpm=40,
            single_fn=lambda p: {"score": 70, "reasoning": "single"},
            batch_fn=lambda p, n: [{"score": 70, "reasoning": "batch"} for _ in range(n)],
            weight=40,
        ),
    ])
    jobs = [{"title": "Physics Teacher", "easy_apply": True}]
    results = scorer.batch_score(jobs)
    assert len(results) == 1
    assert results[0]["score"] == 70 + EASY_APPLY_BONUS
    assert "easy-apply" in results[0]["reasoning"]


def test_call_base_handles_none_content_without_crashing():
    scorer = _make_bare_scorer()
    req = httpx.Request("POST", "https://example.com/v1/chat/completions")
    resp = httpx.Response(
        200,
        json={"choices": [{"message": {"content": None, "reasoning_content": "thinking..."}}]},
        request=req,
    )
    with patch("src.scoring.llm_scorer.httpx.post", return_value=resp):
        assert scorer._call_base("https://example.com/v1/chat/completions", "k", "m", "p") is None


# ---------------------------------------------------------------------------
# 5. Scrapers: Retry-After clamp, TES retry, LinkedIn IB regex, LibyanJobs page failure
# ---------------------------------------------------------------------------

class _DummyScraper(BaseScraper):
    SOURCE_NAME = "dummy"
    BASE_URL = "https://example.com"

    def scrape(self, search_terms=None):
        return []


def test_base_scraper_clamps_retry_after():
    scraper = _DummyScraper()
    req = httpx.Request("GET", "https://example.com/test")
    resp_429 = httpx.Response(429, headers={"Retry-After": "99999"}, request=req)
    slept: list[float] = []

    calls = {"n": 0}
    def fake_fetch(path: str):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.HTTPStatusError("429", request=req, response=resp_429)
        return BeautifulSoup("<html>ok</html>", "lxml")

    scraper.fetch = fake_fetch  # type: ignore[method-assign]
    with patch("src.scrapers.base.time.sleep", side_effect=lambda s: slept.append(s)):
        soup = scraper.fetch_with_retry("/test", attempts=2)
    scraper.close()
    assert soup.get_text() == "ok"
    assert slept == [FETCH_BACKOFF_CAP]


def test_tes_fetch_retries_curl_cffi_on_transient_503():
    scraper = TESScraper()
    calls = {"n": 0}

    class FakeResp:
        def __init__(self, status_code: int, text: str):
            self.status_code = status_code
            self.text = text
            self.headers = {}

    def fake_get(url, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResp(503, "Service Unavailable")
        return FakeResp(200, "<html><body>OK</body></html>")

    fake_curl = MagicMock()
    fake_curl.get.side_effect = fake_get

    with patch.dict("sys.modules", {"curl_cffi": MagicMock(requests=fake_curl)}), \
         patch("src.scrapers.base.time.sleep"):
        soup = scraper.fetch_with_retry("/jobs/search?keywords=Physics", attempts=2)
    scraper.close()
    assert calls["n"] == 2
    assert "OK" in soup.get_text()


def test_linkedin_infer_curriculum_word_boundary_ib():
    assert LinkedInScraper._infer_curriculum("Flexible Physics Teacher - Libya") == []
    assert LinkedInScraper._infer_curriculum("IB Physics Teacher") == ["IB"]
    assert LinkedInScraper._infer_curriculum("International Baccalaureate Physics") == ["IB"]


def test_libyan_jobs_keeps_page1_when_page2_fails():
    scraper = LibyanJobsScraper()
    page1_html = """
    <article class="loadmore-item noo_job">
      <h3><a href="/jobs/physics-1">Physics Teacher</a></h3>
      <span class="job-company">Tripoli International School</span>
    </article>
    """
    def fake_fetch(path: str):
        if "page/2" in path:
            raise httpx.ConnectError("boom")
        return BeautifulSoup(page1_html, "lxml")

    scraper.fetch_with_retry = fake_fetch  # type: ignore[method-assign]
    jobs = scraper.scrape()
    scraper.close()
    assert len(jobs) == 1
    assert jobs[0]["title"] == "Physics Teacher"


# ---------------------------------------------------------------------------
# 6. Agents tools: DuckDuckGo circuit breaker on fresh boot
# ---------------------------------------------------------------------------

def test_web_search_rate_limited_false_on_fresh_boot():
    orig = agent_tools._last_rate_limited_at
    try:
        agent_tools._last_rate_limited_at = 0.0
        with patch("src.agents.tools.time.monotonic", return_value=12.0):
            assert agent_tools._rate_limited() is False
        agent_tools._last_rate_limited_at = 10.0
        with patch("src.agents.tools.time.monotonic", return_value=20.0):
            assert agent_tools._rate_limited() is True
    finally:
        agent_tools._last_rate_limited_at = orig


# ---------------------------------------------------------------------------
# 7. Notifications: None scores, intra-batch dedup, str curriculum, score_reasoning
# ---------------------------------------------------------------------------

def test_send_notifications_handles_none_score_and_intrabatch_dupes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sent_batches: list[list[dict]] = []

    def fake_tg(jobs, cover_letter_paths=None):
        sent_batches.append(jobs)
        return len(jobs)

    jobs = [
        {"title": "Unscored Physics", "school": "S0", "country": "UAE", "url": "https://a/0", "score": None},
        {"title": "Physics Teacher", "school": "Alpha", "country": "UAE", "url": "https://a/1", "score": 85},
        {"title": "Physics Teacher", "school": "Alpha", "country": "UAE", "url": "https://b/1", "score": 85},
    ]
    with patch("src.main.ResearchAgent") as mock_ra, \
         patch("src.main.CoverLetterGenerator") as mock_cl, \
         patch("src.main.send_telegram_alert", side_effect=fake_tg), \
         patch("src.main.send_email_digest", return_value=False):
        mock_ra.return_value.research.side_effect = RuntimeError("skip")
        mock_cl.return_value.generate.return_value = None
        send_notifications(jobs, db=None)

    # Only ONE of the two identical Alpha jobs should have been sent, and None score skipped.
    assert len(sent_batches) == 1
    assert len(sent_batches[0]) == 1
    assert sent_batches[0][0]["url"] == "https://a/1"

    # Second run in db=None mode should suppress it via recorded signature!
    sent_batches.clear()
    with patch("src.main.send_telegram_alert", side_effect=fake_tg), \
         patch("src.main.send_email_digest", return_value=False):
        send_notifications(jobs, db=None)
    assert sent_batches == []


def test_telegram_and_email_handle_str_curriculum_none_and_score_reasoning():
    assert _esc(None) == ""
    assert _format_curriculum("Edexcel") == "Edexcel"
    assert _format_curriculum(["IGCSE", "A-Level"]) == "IGCSE, A-Level"
    assert _format_curriculum(None) == ""

    job = {
        "title": "Physics <Senior> & Lead",
        "school": None,
        "country": "UAE",
        "curriculum": "Edexcel",
        "salary_range": None,
        "score": 90,
        "score_reasoning": "Strong Edexcel fit",
        "url": "https://example.com/j?a=1&b=2",
    }
    html = _build_digest_html([job])
    assert "Edexcel" in html
    assert "E, d, e, x, c, e, l" not in html
    assert "Strong Edexcel fit" in html
    assert "Physics &lt;Senior&gt; &amp; Lead" in html

    captured: list[str] = []
    with patch("src.notify.telegram.settings") as mock_settings, \
         patch("src.notify.telegram._send_message", side_effect=lambda cid, msg: captured.append(msg) or True):
        mock_settings.telegram_bot_token = "tok"
        mock_settings.telegram_chat_id = "123"
        n = send_telegram_alert([job])
    assert n == 1
    assert "Edexcel" in captured[0]
    assert "E, d, e, x, c, e, l" not in captured[0]
    assert "Strong Edexcel fit" in captured[0]


# ---------------------------------------------------------------------------
# 8. Cover letter sanitization & fallback consistency
# ---------------------------------------------------------------------------

def test_cover_letter_sanitization_and_fallback_no_conferral_date():
    sanitized = _sanitize_profile_for_letter({
        "full_name": "Mahmoud Alsini",
        "visa_sponsorship_required": True,
        "min_salary_usd": 4000,
        "phone": "+218-000",
        "facts_constraints": ["No Maths"],
        "target_subjects": ["Physics"],
    })
    assert "visa_sponsorship_required" not in sanitized
    assert "min_salary_usd" not in sanitized
    assert "phone" not in sanitized
    assert "facts_constraints" not in sanitized
    assert sanitized["full_name"] == "Mahmoud Alsini"

    letter = _generate_fallback_letter({"title": "Physics Teacher", "school": "BSO School"}, {"full_name": "Mahmoud Alsini"})
    assert "March 2027" not in letter
    assert "Mahmoud Alsini" in letter


def test_supabase_client_deduplicates_urls_in_upsert_and_uses_days():
    from src.storage.supabase_client import SupabaseClient

    sc = SupabaseClient.__new__(SupabaseClient)
    sc._supports_last_seen = True
    sc._dedup = MagicMock()
    written_rows: list[dict] = []

    def fake_write(rows, jobs=None):
        written_rows.extend(rows)
        return len(rows)

    sc._write_rows = fake_write  # type: ignore[method-assign]
    count = sc.upsert_jobs([
        {"url": "https://example.com/1", "title": "Physics A"},
        {"url": "https://example.com/1", "title": "Physics A updated"},
        {"url": "https://example.com/2", "title": "Physics B"},
    ])
    assert count == 2
    assert len(written_rows) == 2
    assert {r["url"] for r in written_rows} == {"https://example.com/1", "https://example.com/2"}
