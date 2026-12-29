"""
DataForSEO API Client - Refactored Class-Based Interface

This module provides a clean, class-based interface to the DataForSEO API where each
endpoint has standardized methods: live(), live_all(), post(), post_all(), upload().

Usage:
    from skyward.data.dataforseo import DataForSEOClient, ClientConfig

    client = DataForSEOClient(
        username=cfg.dataforseo_username,
        password=cfg.dataforseo_password,
        config=ClientConfig(location_code=2840, debug=True),
    )

    # Backlinks (individual)
    df = client.backlinks_backlinks.live("https://example.com", limit=100)
    df = await client.backlinks_backlinks.live_all(urls, batch_size=10)
    client.backlinks_backlinks.upload(bq_client, df, job_id="job-123")

    # Backlinks (bulk summary — up to 1000 targets per call)
    df = await client.backlinks_bulk_pages_summary.live_all(urls, batch_size=1000)
    client.backlinks_bulk_pages_summary.upload(bq_client, df, job_id="job-123")

    # SERP with POST/GET workflow
    df = await client.serp_google_organic.post_all(keywords)
    paa_df = client.serp_google_organic.extract_paa(df)
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Generator, List, TYPE_CHECKING

import requests
from requests.adapters import HTTPAdapter
from requests.auth import HTTPBasicAuth
from urllib3.util.retry import Retry

from skyward.data.dataforseo.run import active_unit

if TYPE_CHECKING:
    from skyward.data.bigquery import BigQueryClient

logger = logging.getLogger(__name__)


# =============================================================================
# Configuration
# =============================================================================


@dataclass
class ClientConfig:
    """Configuration for DataForSEO client behavior."""

    location_code: int = 2840  # Default: United States
    language_code: str = "en"
    max_retries: int = 5
    retry_delay: int = 5
    batch_size: int = 10
    batch_delay: float = 1.0
    debug: bool = False
    # Task-mode (POST/GET) timeouts — Phase 1 default 2h. Phase 2 will change
    # timeout behavior from "raise" to "hand off to detached mode"; these
    # fields are likely to remain.
    task_total_timeout: int = 7200  # 2 hours in seconds
    task_poll_interval: int = 30  # seconds between tasks_ready polls
    # Standard-mode collector path (ClickUp 86bac9q9y): when True, post_all submits +
    # tracks in BQ and waits on dfs_job_summary instead of polling DFS in-process.
    # Off by default = legacy in-process behavior. Per-call `use_collector=` overrides.
    use_collector: bool = False


# =============================================================================
# Parent Client
# =============================================================================


class DataForSEOClient:
    """
    Parent client that provides access to all DataForSEO API endpoints.

    Each endpoint is accessed via a property that returns a lazily-initialized
    endpoint class with standardized methods: live(), live_all(), post(),
    post_all(), and upload().
    """

    BASE_URL = "https://api.dataforseo.com/v3"

    def __init__(
        self,
        username: str,
        password: str,
        config: ClientConfig | None = None,
        bq_client: "BigQueryClient | None" = None,
    ):
        if not username or not password:
            raise RuntimeError(
                "Missing DataForSEO credentials. Set DATAFORSEO_API_LOGIN and "
                "DATAFORSEO_API_PASSWORD in your environment or .env file."
            )

        self._username = username
        self._password = password
        self._auth = HTTPBasicAuth(username, password)
        self.config = config or ClientConfig()
        self.bq_client = bq_client
        self._meta_client = None
        self._balance_cache: tuple[float, dict] | None = None
        self._balance_lock = threading.Lock()
        self._cost_estimator = None
        self._locations = None

        # Create default session with retry logic
        self._session = self._create_session()

        # Lazy-initialized endpoint instances (imported on first property access)
        self._backlinks_anchors = None
        self._backlinks_backlinks = None
        self._backlinks_bulk_pages_summary = None
        self._backlinks_history = None
        self._backlinks_referring_domains = None
        self._backlinks_summary = None
        self._serp_google_organic = None
        self._dataforseo_labs_google_keyword_suggestions = None
        self._dataforseo_labs_google_related_keywords = None
        self._dataforseo_labs_google_ranked_keywords = None
        self._dataforseo_labs_google_keyword_overview = None
        self._dataforseo_labs_google_search_intent = None
        self._dataforseo_labs_google_domain_rank_overview = None
        self._dataforseo_labs_google_bulk_traffic_estimation = None
        self._keywords_data_google_ads_search_volume = None
        self._ai_optimization_chat_gpt_llm_scraper = None

    @property
    def meta_client(self):
        """Supabase-backed MetaClient for domain resolution (v1.5.0+).

        Meta lives in the skyward-ops Supabase ``meta`` schema, not BigQuery.
        Built lazily from ``SUPABASE_DB_URL``; returns None when that's unset so
        callers that pass ``domain=None`` (opt out of domain tagging) never need it.
        """
        if self._meta_client is None:
            from skyward.config import load_config
            from skyward.data.meta import MetaClient
            from skyward.data.supabase import SupabaseClient
            db_url = load_config().supabase_db_url
            if not db_url:
                return None
            self._meta_client = MetaClient(SupabaseClient(db_url))
        return self._meta_client

    # -------------------------------------------------------------------------
    # Low-level HTTP methods
    # -------------------------------------------------------------------------

    def _create_session(self) -> requests.Session:
        """Create a new session with auth and retry logic for 429/5xx errors."""
        session = requests.Session()
        session.auth = self._auth
        retry = Retry(
            total=self.config.max_retries,
            backoff_factor=2,          # exponential: ~2s, 4s, 8s, 16s between retries
            backoff_jitter=1.0,        # + up to 1s random jitter so concurrent workers (the
                                       # collector fans out task_get across threads) don't all
                                       # back off and retry in lockstep after a shared 429
            backoff_max=30,            # cap any single backoff wait at 30s
            status_forcelist=[429, 500, 502, 503, 504],
            respect_retry_after_header=True,  # obey DFS's Retry-After header on 429 when present
        )
        session.mount("https://", HTTPAdapter(max_retries=retry))
        return session

    def _record_unattributed(self, url: str, payload, resp, http_status) -> None:
        """Cost-log a billed call made outside any run (no RunUnit is active).

        Probes, scripts and other callers of `_post` used to spend without writing a
        cost_log row, so the balance fell with nothing to account for it. Written
        straight away, one call at a time, under job_id 'unattributed'. A client without
        a bq_client cannot log; the call itself is unaffected either way.
        """
        if self.bq_client is None:
            return
        from skyward.data.dataforseo.cost_log import CostLogWriter, unattributed_cost_rows
        rows = unattributed_cost_rows(url, payload, resp, http_status)
        if not rows:
            return
        writer = CostLogWriter(self.bq_client, flush_every=len(rows))
        writer.add(rows)
        writer.close()

    def _post(
        self,
        endpoint: str,
        payload: list,
        session: requests.Session | None = None,
        max_retries: int | None = None,
        retry_delay: int | None = None,
        status_sink: dict | None = None,
        timeout: float = 30,
    ) -> dict | None:
        """Send a POST request to a DataForSEO endpoint with retry logic.

        `timeout` is the per-attempt transport timeout in seconds. Slow live endpoints
        (the ChatGPT scraper answers in up to two minutes) pass a longer one.

        If `status_sink` is provided, it is populated with the transport-level
        `http_status` (the HTTP status code, or None on a network failure where no
        response came back) and `error` (the exception repr, if any) for the LAST
        attempt — used by the debug logger to tell an API-empty (200) apart from a
        network issue. Omitting it leaves behavior unchanged.
        """
        sess = session or self._session
        max_retries = max_retries or self.config.max_retries
        retry_delay = retry_delay or self.config.retry_delay

        for attempt in range(max_retries):
            if status_sink is not None:
                status_sink["http_status"] = None
                status_sink["error"] = ""
            resp = None
            try:
                resp = sess.post(endpoint, json=payload, timeout=timeout)
                if status_sink is not None:
                    status_sink["http_status"] = resp.status_code
                resp.raise_for_status()
                data = resp.json()
                # Cost recording must never fail a successful data pull
                unit = active_unit()
                try:
                    if unit is not None:
                        unit.record_http(endpoint, payload, data, resp.status_code)
                    else:
                        self._record_unattributed(endpoint, payload, data, resp.status_code)
                except Exception as e:  # noqa: BLE001
                    logger.warning("Failed to record cost for successful HTTP response: %r", e)
                return data
            except Exception as e:
                if status_sink is not None:
                    status_sink["error"] = repr(e)
                if self.config.debug:
                    print(f"Attempt {attempt + 1}/{max_retries} failed: {e}")
                # `resp` only exists once `sess.post` returned -- a 2xx here means
                # `raise_for_status()` passed and the failure is downstream (resp.json()
                # raised, or something after it did). DataForSEO has already billed this
                # request. About to retry with the SAME payload bills it again while this
                # first, billed attempt is never recorded anywhere -- a money-visibility
                # gap, not just a retry. Non-2xx statuses and transport failures (resp is
                # still None) are excluded: DFS did not bill for those.
                if resp is not None and 200 <= resp.status_code < 300:
                    logger.warning(
                        "DataForSEO billed request likely lost: endpoint=%s http_status=%s "
                        "attempt=%d/%d -- the response could not be parsed/used, so this "
                        "will be retried with the same payload. DataForSEO has already "
                        "billed the failed attempt and that charge cannot be attributed "
                        "to any job; a zero-cost marker row is being written to cost_log "
                        "so the gap stays visible.",
                        endpoint, resp.status_code, attempt + 1, max_retries,
                    )
                    unit = active_unit()
                    if unit is not None:
                        try:
                            unit.record_unattributed_billed_retry(
                                endpoint, payload, resp.status_code, attempt + 1)
                        except Exception as marker_exc:  # noqa: BLE001
                            logger.warning(
                                "Failed to record unattributed billed retry marker: %r",
                                marker_exc)
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)
        return None

    def _get(
        self,
        endpoint: str,
        session: requests.Session | None = None,
        max_retries: int | None = None,
        retry_delay: int | None = None,
    ) -> dict | None:
        """Send a GET request to a DataForSEO endpoint with retry logic."""
        sess = session or self._session
        max_retries = max_retries or self.config.max_retries
        retry_delay = retry_delay or self.config.retry_delay

        for attempt in range(max_retries):
            try:
                resp = sess.get(endpoint, timeout=30)
                resp.raise_for_status()
                return resp.json()
            except Exception as e:
                if self.config.debug:
                    print(f"Attempt {attempt + 1}/{max_retries} failed: {e}")
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)
        return None

    # -------------------------------------------------------------------------
    # POST/GET workflow methods (generic)
    # -------------------------------------------------------------------------

    def get_task_result(
        self,
        url: str,
        session: requests.Session | None = None,
    ) -> tuple[dict | None, str | None]:
        """
        GET a task result and handle common POST/GET workflow status codes.

        Args:
            url: Full URL to task_get endpoint (with task_id)
            session: Optional session (uses default if not provided)

        Returns:
            (task_data, None) - success, task_data contains result to parse
            (None, None) - not ready, caller should retry
            (None, "error message") - permanent error
        """
        data = self._get(url, session, max_retries=1, retry_delay=0)

        if not data:
            return (None, None)  # Treat as not ready

        tasks_list = data.get("tasks", [])
        if not tasks_list:
            return (None, None)  # Not ready

        task_data = tasks_list[0]
        status = task_data.get("status_code", 0)

        # Not ready - task still processing
        # 40601 = "Task Handed" - received but not yet queued
        # 40602 = "Task In Queue" - queued but not yet processed
        # 40202 = "Rate-limit per minute exceeded"
        if status in (40601, 40602, 40202):
            return (None, None)

        # Permanent error - task not found
        if status == 40402:
            return (None, "task_not_found (40402)")

        # Other error
        if status != 20000:
            return (None, f"status_{status}")

        # Success - check if result has data
        result = task_data.get("result", [])
        if not result or result[0] is None:
            return (None, None)  # Not ready

        items = result[0].get("items")
        if items is None:
            return (None, None)  # Not ready

        # Success with data - return task_data for endpoint to parse
        return (task_data, None)

    def tasks_ready(
        self,
        endpoint: str,
        session: requests.Session | None = None,
    ) -> list[str]:
        """
        Check which tasks are ready for any POST/GET endpoint.

        Args:
            endpoint: Base endpoint path (e.g., "serp/google/organic")

        Returns:
            List of task IDs that are ready (up to 1000 per call)
        """
        url = f"{self.BASE_URL}/{endpoint}/tasks_ready"
        data = self._get(url, session, max_retries=1, retry_delay=0)

        if not data:
            return []

        ready_ids = []
        for task in data.get("tasks", []):
            result = task.get("result")
            if result:
                for item in result:
                    task_id = item.get("id")
                    if task_id:
                        ready_ids.append(task_id)
        return ready_ids

    def tasks_fixed(
        self,
        endpoint: str,
        session: requests.Session | None = None,
    ) -> list[dict]:
        """
        Check which tasks failed/errored for any POST/GET endpoint.

        Args:
            endpoint: Base endpoint path (e.g., "serp/google/organic")

        Returns:
            List of dicts with {id, status_code, status_message}
        """
        url = f"{self.BASE_URL}/{endpoint}/tasks_fixed"
        data = self._get(url, session, max_retries=1, retry_delay=0)

        if not data:
            return []

        fixed_tasks = []
        for task in data.get("tasks", []):
            result = task.get("result")
            if result:
                for item in result:
                    fixed_tasks.append({
                        "id": item.get("id"),
                        "status_code": item.get("status_code"),
                        "status_message": item.get("status_message"),
                    })
        return fixed_tasks

    # -------------------------------------------------------------------------
    # Utility methods
    # -------------------------------------------------------------------------

    @staticmethod
    def _chunked(iterable: List[str], size: int) -> Generator[List[str], None, None]:
        """Yield successive chunks of length `size` from iterable."""
        for i in range(0, len(iterable), size):
            yield iterable[i : i + size]

    # -------------------------------------------------------------------------
    # Endpoint properties (lazy initialization)
    # -------------------------------------------------------------------------

    @property
    def backlinks_backlinks(self):
        """Access the backlinks/backlinks/live endpoint."""
        if self._backlinks_backlinks is None:
            from skyward.data.dataforseo.endpoints.backlinks_backlinks import BacklinksBacklinks
            self._backlinks_backlinks = BacklinksBacklinks(self)
        return self._backlinks_backlinks

    @property
    def backlinks_bulk_pages_summary(self):
        """Access the backlinks/bulk_pages_summary/live endpoint."""
        if self._backlinks_bulk_pages_summary is None:
            from skyward.data.dataforseo.endpoints.backlinks_bulk_pages_summary import BacklinksBulkPagesSummary
            self._backlinks_bulk_pages_summary = BacklinksBulkPagesSummary(self)
        return self._backlinks_bulk_pages_summary

    @property
    def backlinks_history(self):
        """Access the backlinks/history/live endpoint."""
        if self._backlinks_history is None:
            from skyward.data.dataforseo.endpoints.backlinks_history import BacklinksHistory
            self._backlinks_history = BacklinksHistory(self)
        return self._backlinks_history

    @property
    def backlinks_anchors(self):
        """Access the backlinks/anchors/live endpoint."""
        if self._backlinks_anchors is None:
            from skyward.data.dataforseo.endpoints.backlinks_anchors import BacklinksAnchors
            self._backlinks_anchors = BacklinksAnchors(self)
        return self._backlinks_anchors

    @property
    def backlinks_referring_domains(self):
        """Access the backlinks/referring_domains/live endpoint."""
        if self._backlinks_referring_domains is None:
            from skyward.data.dataforseo.endpoints.backlinks_referring_domains import BacklinksReferringDomains
            self._backlinks_referring_domains = BacklinksReferringDomains(self)
        return self._backlinks_referring_domains

    @property
    def backlinks_summary(self):
        """Access the backlinks/summary/live endpoint."""
        if self._backlinks_summary is None:
            from skyward.data.dataforseo.endpoints.backlinks_summary import BacklinksSummary
            self._backlinks_summary = BacklinksSummary(self)
        return self._backlinks_summary

    @property
    def serp_google_organic(self):
        """Access the serp/google/organic endpoint (live and POST/GET)."""
        if self._serp_google_organic is None:
            from skyward.data.dataforseo.endpoints.serp_google_organic import SerpGoogleOrganic
            self._serp_google_organic = SerpGoogleOrganic(self)
        return self._serp_google_organic

    @property
    def dataforseo_labs_google_keyword_suggestions(self):
        """Access the dataforseo_labs/google/keyword_suggestions/live endpoint."""
        if self._dataforseo_labs_google_keyword_suggestions is None:
            from skyward.data.dataforseo.endpoints.dataforseo_labs_google_keyword_suggestions import DataforseoLabsGoogleKeywordSuggestions
            self._dataforseo_labs_google_keyword_suggestions = DataforseoLabsGoogleKeywordSuggestions(self)
        return self._dataforseo_labs_google_keyword_suggestions

    @property
    def dataforseo_labs_google_related_keywords(self):
        """Access the dataforseo_labs/google/related_keywords/live endpoint."""
        if self._dataforseo_labs_google_related_keywords is None:
            from skyward.data.dataforseo.endpoints.dataforseo_labs_google_related_keywords import DataforseoLabsGoogleRelatedKeywords
            self._dataforseo_labs_google_related_keywords = DataforseoLabsGoogleRelatedKeywords(self)
        return self._dataforseo_labs_google_related_keywords

    @property
    def dataforseo_labs_google_ranked_keywords(self):
        """Access the dataforseo_labs/google/ranked_keywords/live endpoint."""
        if self._dataforseo_labs_google_ranked_keywords is None:
            from skyward.data.dataforseo.endpoints.dataforseo_labs_google_ranked_keywords import DataforseoLabsGoogleRankedKeywords
            self._dataforseo_labs_google_ranked_keywords = DataforseoLabsGoogleRankedKeywords(self)
        return self._dataforseo_labs_google_ranked_keywords

    @property
    def dataforseo_labs_google_keyword_overview(self):
        """Access the dataforseo_labs/google/keyword_overview/live endpoint."""
        if self._dataforseo_labs_google_keyword_overview is None:
            from skyward.data.dataforseo.endpoints.dataforseo_labs_google_keyword_overview import DataforseoLabsGoogleKeywordOverview
            self._dataforseo_labs_google_keyword_overview = DataforseoLabsGoogleKeywordOverview(self)
        return self._dataforseo_labs_google_keyword_overview

    @property
    def dataforseo_labs_google_bulk_traffic_estimation(self):
        """Access the dataforseo_labs/google/bulk_traffic_estimation/live endpoint."""
        if self._dataforseo_labs_google_bulk_traffic_estimation is None:
            from skyward.data.dataforseo.endpoints.dataforseo_labs_google_bulk_traffic_estimation import DataforseoLabsGoogleBulkTrafficEstimation
            self._dataforseo_labs_google_bulk_traffic_estimation = DataforseoLabsGoogleBulkTrafficEstimation(self)
        return self._dataforseo_labs_google_bulk_traffic_estimation

    @property
    def dataforseo_labs_google_search_intent(self):
        """Access the dataforseo_labs/google/search_intent/live endpoint."""
        if self._dataforseo_labs_google_search_intent is None:
            from skyward.data.dataforseo.endpoints.dataforseo_labs_google_search_intent import DataforseoLabsGoogleSearchIntent
            self._dataforseo_labs_google_search_intent = DataforseoLabsGoogleSearchIntent(self)
        return self._dataforseo_labs_google_search_intent

    @property
    def dataforseo_labs_google_domain_rank_overview(self):
        """Access the dataforseo_labs/google/domain_rank_overview/live endpoint."""
        if self._dataforseo_labs_google_domain_rank_overview is None:
            from skyward.data.dataforseo.endpoints.dataforseo_labs_google_domain_rank_overview import DataforseoLabsGoogleDomainRankOverview
            self._dataforseo_labs_google_domain_rank_overview = DataforseoLabsGoogleDomainRankOverview(self)
        return self._dataforseo_labs_google_domain_rank_overview

    @property
    def keywords_data_google_ads_search_volume(self):
        """Access the keywords_data/google_ads/search_volume/live endpoint."""
        if self._keywords_data_google_ads_search_volume is None:
            from skyward.data.dataforseo.endpoints.keywords_data_google_ads_search_volume import KeywordsDataGoogleAdsSearchVolume
            self._keywords_data_google_ads_search_volume = KeywordsDataGoogleAdsSearchVolume(self)
        return self._keywords_data_google_ads_search_volume

    @property
    def ai_optimization_chat_gpt_llm_scraper(self):
        """Access the ai_optimization/chat_gpt/llm_scraper endpoint (ChatGPT fan-out queries)."""
        if self._ai_optimization_chat_gpt_llm_scraper is None:
            from skyward.data.dataforseo.endpoints.ai_optimization_chat_gpt_llm_scraper import AiOptimizationChatGptLlmScraper
            self._ai_optimization_chat_gpt_llm_scraper = AiOptimizationChatGptLlmScraper(self)
        return self._ai_optimization_chat_gpt_llm_scraper

    # -------------------------------------------------------------------------
    # Legacy compatibility properties
    # -------------------------------------------------------------------------

    @property
    def usr(self) -> str:
        """Legacy compatibility: username."""
        return self._username

    @property
    def pwd(self) -> str:
        """Legacy compatibility: password."""
        return self._password

    def post(self, endpoint: str, payload: list) -> dict | None:
        """Legacy compatibility: POST method."""
        return self._post(endpoint, payload)

    # -------------------------------------------------------------------------
    # Location helper methods
    # -------------------------------------------------------------------------

    def get_serp_locations(self) -> list[dict]:
        """
        Retrieve all SERP-supported locations from DataForSEO.

        Returns:
            List of location entries with keys like 'location_code', 'location_name',
            'location_type', 'country_iso_code', etc. Returns empty list on failure.
        """
        url = f"{self.BASE_URL}/serp/google/locations"
        resp = self._get(url)
        if resp:
            try:
                return resp["tasks"][0]["result"]
            except (KeyError, IndexError):
                pass
        return []

    def get_balance(self) -> dict:
        """
        Retrieve DataForSEO account balance and lifetime spend.

        Returns:
            Dict with keys:
              balance (float):  current USD balance — negative means overdrawn
              total   (float):  lifetime amount spent in USD
              raw     (dict):   full `money` block from the API response
        """
        url = f"{self.BASE_URL}/appendix/user_data"
        resp = self._get(url)
        try:
            money = resp["tasks"][0]["result"][0].get("money", {}) or {}
        except (TypeError, KeyError, IndexError):
            money = {}
        return {
            "balance": float(money.get("balance", 0.0) or 0.0),
            "total": float(money.get("total", 0.0) or 0.0),
            "raw": money,
        }

    def get_balance_cached(self, max_age_s: float = 60.0) -> dict:
        """`get_balance()` cached on this client for `max_age_s` seconds.

        Failed reads (empty `raw`) are not cached. Speed only; nothing is linked by time.
        """
        now = time.monotonic()
        with self._balance_lock:
            cached = self._balance_cache
            if cached is not None and (now - cached[0]) < max_age_s:
                return cached[1]
        info = self.get_balance()
        if info.get("raw"):
            with self._balance_lock:
                self._balance_cache = (time.monotonic(), info)
        return info

    @property
    def cost_estimator(self):
        """Prices run plans from DataForSEO.cost_estimates + observed actuals (cached)."""
        if self._cost_estimator is None:
            from skyward.data.dataforseo.estimates import CostEstimator
            self._cost_estimator = CostEstimator(self)
        return self._cost_estimator

    def get_job_cost(self, job_id: str, by: str = "endpoint"):
        """Actual DataForSEO spend for a job, from DataForSEO.job_costs.

        by="total" -> one row; "endpoint" -> per endpoint and mode;
        "upload_id" -> per endpoint, mode and save window.
        """
        groups = {
            "total": [],
            "endpoint": ["endpoint", "endpoint_mode"],
            "upload_id": ["endpoint", "endpoint_mode", "upload_id"],
        }
        if by not in groups:
            raise ValueError(f"by must be one of {sorted(groups)}")
        if self.bq_client is None:
            raise RuntimeError("get_job_cost requires a BigQuery client.")
        from google.cloud import bigquery

        cols = groups[by]
        select = "".join(f"{c}, " for c in cols)
        sql = (
            f"SELECT {select}ROUND(SUM(total_cost_usd), 6) AS total_cost_usd, "
            f"SUM(billed_tasks) AS billed_tasks, SUM(result_rows) AS result_rows "
            f"FROM `{self.bq_client.client.project}.DataForSEO.job_costs` WHERE job_id = @job_id"
        )
        if cols:
            sql += f" GROUP BY {', '.join(cols)} ORDER BY {', '.join(cols)}"
        cfg = bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("job_id", "STRING", job_id)])
        return self.bq_client.client.query(sql, job_config=cfg).result().to_dataframe()

    def get_job_progress(self, job_id: str, endpoint: str | None = None):
        """Progress percentage and cost so far for a job's runs, from DataForSEO.job_progress."""
        if self.bq_client is None:
            raise RuntimeError("get_job_progress requires a BigQuery client.")
        from google.cloud import bigquery

        params = [bigquery.ScalarQueryParameter("job_id", "STRING", job_id)]
        sql = (f"SELECT * FROM `{self.bq_client.client.project}.DataForSEO.job_progress` "
               f"WHERE job_id = @job_id")
        if endpoint is not None:
            sql += " AND endpoint = @endpoint"
            params.append(bigquery.ScalarQueryParameter("endpoint", "STRING", endpoint))
        cfg = bigquery.QueryJobConfig(query_parameters=params)
        return self.bq_client.client.query(sql, job_config=cfg).result().to_dataframe()

    @property
    def locations(self):
        """Cached location catalog (DataForSEO.locations)."""
        if self._locations is None:
            from skyward.data.dataforseo.locations import LocationCatalog
            self._locations = LocationCatalog(self)
        return self._locations

    def refresh_locations(self) -> int:
        """Pull the SERP, Google Ads and Labs location lists (free) and replace the cache."""
        return self.locations.refresh()

    def get_locations(self, *, location_type: str | None = None,
                      country_iso_code: str | None = None, supported_by: str | None = None,
                      location_code: int | None = None) -> list[dict]:
        """Read locations from the cache. `supported_by` is in_serp, in_google_ads or in_labs."""
        return self.locations.get(location_type=location_type, country_iso_code=country_iso_code,
                                  supported_by=supported_by, location_code=location_code)

    def find_code(self, name: str, location_list: list[dict] | None = None) -> list[dict]:
        """Search locations by (partial) name. Defaults to the cached catalog."""
        if location_list is None:
            location_list = self.get_locations()
        name_lower = name.lower()
        return [loc for loc in location_list if name_lower in loc["location_name"].lower()]

    def find_location_name(self, code: int) -> str | None:
        """Human-readable name for a location code, from the cached catalog."""
        rows = self.get_locations(location_code=int(code))
        return rows[0]["location_name"] if rows else None

    def find_city_code(self, city_name: str, location_list: list[dict] | None = None) -> list[dict]:
        """Search cities by (partial) name. Defaults to the cached catalog."""
        if location_list is None:
            location_list = self.get_locations(location_type="City")
        city_name_lower = city_name.lower()
        return [
            loc for loc in location_list
            if loc["location_type"].lower() == "city"
            and city_name_lower in loc["location_name"].split(",")[0].lower()
        ]

    def find_state_code(self, state_name: str, location_list: list[dict] | None = None) -> list[dict]:
        """Search states by (partial) name. Defaults to the cached catalog."""
        if location_list is None:
            location_list = self.get_locations(location_type="State")
        state_name_lower = state_name.lower()
        return [
            loc for loc in location_list
            if loc["location_type"].lower() == "state"
            and state_name_lower in loc["location_name"].lower()
        ]

    def find_country_code(self, country_name: str, location_list: list[dict] | None = None) -> list[dict]:
        """Search countries by (partial) name. Defaults to the cached catalog."""
        if location_list is None:
            location_list = self.get_locations(location_type="Country")
        country_name_lower = country_name.lower()
        return [
            loc for loc in location_list
            if loc["location_type"].lower() == "country"
            and country_name_lower in loc["location_name"].lower()
        ]

