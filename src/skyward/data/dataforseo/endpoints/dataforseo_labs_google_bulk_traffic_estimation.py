"""dataforseo_labs_google_bulk_traffic_estimation — v3/dataforseo_labs/google/bulk_traffic_estimation/live

Estimated monthly organic traffic for many domains at once (organic only).
DataForSEO accepts up to 1,000 targets a request, but a 1,000-target batch was
refused with "Invalid Field: targets" on 2026-11-09, so batches are 250, and
targets DataForSEO rejects (IPs, hosts without a dot, invalid characters) are
dropped before sending. Used by Phase 5's quality-link rule (1,000+ US visits).
"""

from __future__ import annotations

import asyncio
import functools
import math
import re
import time
from typing import Any

import pandas as pd

from skyward.data.dataforseo.base import _UNSET, BaseEndpoint
from skyward.data.dataforseo.run import DEFAULT_BALANCE_BUFFER
from skyward.functions import _validate_job_id

BATCH_MAX = 250
_HOST = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_IP = re.compile(r"^[\d.]+$")


class DataforseoLabsGoogleBulkTrafficEstimation(BaseEndpoint):
    LIVE_URL = "dataforseo_labs/google/bulk_traffic_estimation/live"
    POST_URL = None
    TABLE_NAME = "dataforseo_labs-google-bulk_traffic_estimation"
    DATASET = "DataForSEO"

    @staticmethod
    def clean_targets(targets: list[str]) -> list[str]:
        """Lowercased, de-duplicated domains DataForSEO will accept, in input order."""
        out: list[str] = []
        for t in targets:
            d = str(t).strip().lower()
            if _HOST.match(d) and not _IP.match(d) and d not in out:
                out.append(d)
        return out

    def _build_payload(self, target: str | list[str], **kwargs) -> list[dict]:
        targets = target if isinstance(target, list) else [target]
        return [{
            "targets": targets,
            "location_code": kwargs.get("location_code", self.config.location_code),
            "language_code": kwargs.get("language_code", self.config.language_code),
            "item_types": ["organic"],
        }]

    def plan(self, targets, *, endpoint_mode="live", **kwargs):
        batch = min(kwargs.get("batch_size") or BATCH_MAX, BATCH_MAX)
        n = len(targets)
        return self._make_plan(targets, endpoint_mode, requests=math.ceil(n / batch),
                               items=n, max_rows=n, batch_size=batch)

    def _empty(self) -> pd.DataFrame:
        return pd.DataFrame(columns=self._get_schema() + ["task_id"])

    def _parse_response(self, response: dict, target: str | list[str]) -> pd.DataFrame:
        try:
            task = (response.get("tasks") or [None])[0]
            result = ((task or {}).get("result") or [None])[0]
            items = (result or {}).get("items") or []
        except Exception:
            return self._empty()
        if not items:
            return self._empty()

        rows = []
        for item in items:
            organic = (item.get("metrics") or {}).get("organic") or {}
            rows.append({
                "target": item.get("target"),
                "location_code": result.get("location_code"),
                "language_code": result.get("language_code"),
                "organic_etv": organic.get("etv") or 0,
                "organic_count": organic.get("count") or 0,
                "organic_estimated_paid_traffic_cost": organic.get("estimated_paid_traffic_cost"),
                "task_id": task.get("id", ""),
            })
        return pd.DataFrame(rows)

    def _get_schema(self) -> list[str]:
        return ["target", "location_code", "language_code", "organic_etv",
                "organic_count", "organic_estimated_paid_traffic_cost"]

    def _get_dedupe_keys(self) -> list[str]:
        return ["target", "location_code"]

    def _cast_types(self, df: pd.DataFrame) -> pd.DataFrame:
        for col in ("organic_etv", "organic_estimated_paid_traffic_cost"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        for col in ("location_code", "organic_count"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")
        for col in ("target", "language_code"):
            if col in df.columns:
                df[col] = df[col].astype("string")
        return df

    def _fetch_live(self, target, **kwargs) -> pd.DataFrame:
        cfg = self.config
        kwargs.pop("_debug_collector", None)  # accepted, not yet captured
        max_retries = kwargs.pop("max_retries", cfg.max_retries)
        retry_delay = kwargs.pop("retry_delay", cfg.retry_delay)
        debug = kwargs.pop("debug", cfg.debug)
        targets = target if isinstance(target, list) else [target]
        return self._fetch_keyword_batch(
            targets, label="bulk_traffic_estimation",
            build_payload=lambda ts: self._build_payload(ts, **kwargs),
            parse=self._parse_response, empty=self._empty,
            max_retries=max_retries, retry_delay=retry_delay, debug=debug,
            # No items is a real answer, not a glitch; resending re-bills the task.
            retry_empty=False)

    async def live_all(self, *args, **kwargs) -> pd.DataFrame:
        """Async wrapper over _live_all_sync, so callers can `await` uniformly."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, functools.partial(self._live_all_sync, *args, **kwargs))

    def _live_all_sync(
        self,
        targets: list[str],
        *,
        domain: Any = _UNSET,
        domain_id: Any = _UNSET,
        job_id: str,
        interactive: bool = False,
        upload: bool = True,
        batch_size: int = BATCH_MAX,
        batch_delay: float = 0.2,
        balance_buffer: float = DEFAULT_BALANCE_BUFFER,
        ignore_balance_check: bool = False,
        ignore_location_check: bool = False,
        upload_batch_rows: int | None = None,
        **kwargs,
    ) -> pd.DataFrame:
        """Cleans targets, chunks them into batches of up to 250 and fetches each.

        Every request is cost-logged; rows are saved in windows and the combined
        DataFrame is returned."""
        _validate_job_id(job_id)
        targets = self.clean_targets(list(targets))
        resolved = self._resolve_domain(domain, domain_id, interactive)
        batch_size = min(batch_size, BATCH_MAX)
        total = math.ceil(len(targets) / batch_size) if targets else 0

        run = self._start_run(
            targets, job_id=job_id, resolved=resolved, endpoint_mode="live",
            upload=upload, balance_buffer=balance_buffer,
            ignore_balance_check=ignore_balance_check,
            ignore_location_check=ignore_location_check, upload_batch_rows=upload_batch_rows,
            plan_kwargs={**kwargs, "batch_size": batch_size},
            empty_columns=self._get_schema() + ["domain_id", "domain", "endpoint_mode"],
        )
        try:
            for idx, chunk in enumerate(self._client._chunked(targets, batch_size), start=1):
                run.run_unit(chunk, lambda c=chunk: self._fetch_live(c, **kwargs))
                if idx < total:
                    time.sleep(batch_delay)
        except BaseException as exc:
            run.close(error=exc)
            raise
        return run.close()
