"""dataforseo_labs/google/bulk_traffic_estimation: estimated organic traffic per domain.

Phase 5 (skyward-seo-pipeline) needs it for the quality-link rule: a linking site
counts only with 1,000+ estimated US organic visits a month.
"""
import pytest

from skyward.data.dataforseo import ClientConfig, DataForSEOClient
from skyward.data.dataforseo.cost_rates import rates_by_key


@pytest.fixture
def client():
    return DataForSEOClient(username="u", password="p", bq_client=None,
                            config=ClientConfig(language_code="en", location_code=2840))


@pytest.fixture
def ep(client):
    return client.dataforseo_labs_google_bulk_traffic_estimation


def test_client_exposes_endpoint(ep):
    assert ep.LIVE_URL == "dataforseo_labs/google/bulk_traffic_estimation/live"
    assert ep.TABLE_NAME == "dataforseo_labs-google-bulk_traffic_estimation"
    assert ep.location_flag == "in_labs"


def test_payload_sends_targets_location_language_and_organic(ep):
    payload = ep._build_payload(["a.com", "b.com"], location_code=2036, language_code="es")[0]
    assert payload == {"targets": ["a.com", "b.com"], "location_code": 2036,
                       "language_code": "es", "item_types": ["organic"]}


def test_payload_defaults_to_config_location(ep):
    payload = ep._build_payload("a.com")[0]
    assert payload["targets"] == ["a.com"]
    assert payload["location_code"] == 2840 and payload["language_code"] == "en"


def test_clean_targets_drops_what_dataforseo_rejects(ep):
    # A batch holding one of these was refused whole ('Invalid Field: targets').
    got = ep.clean_targets(["A.com", "b.co.uk", "1.2.3.4", "localhost", "bad_host.com",
                            "a.com", "https://c.com"])
    assert got == ["a.com", "b.co.uk"]


def test_plan_chunks_at_250(ep):
    plan = ep.plan([f"d{i}.com" for i in range(600)])
    assert (plan.planned_requests, plan.planned_items, plan.planned_max_rows) == (3, 600, 600)


def test_parse_reads_organic_metrics_per_target(ep):
    resp = {"tasks": [{"id": "t1", "result": [{
        "location_code": 2840, "language_code": "en",
        "items": [
            {"target": "a.com", "metrics": {"organic": {
                "etv": 1234.5, "count": 80, "estimated_paid_traffic_cost": 99.0}}},
            {"target": "b.com", "metrics": None},
        ]}]}]}
    df = ep._parse_response(resp, ["a.com", "b.com"])
    rows = df.set_index("target").to_dict("index")
    assert rows["a.com"]["organic_etv"] == 1234.5
    assert rows["a.com"]["organic_count"] == 80
    assert rows["a.com"]["location_code"] == 2840
    assert rows["b.com"]["organic_etv"] == 0
    assert set(df["task_id"]) == {"t1"}


def test_parse_empty_response_has_schema(ep):
    df = ep._parse_response({"tasks": []}, ["a.com"])
    assert df.empty and "organic_etv" in df.columns


def test_rate_is_labs_per_task_plus_per_target():
    r = rates_by_key()[("dataforseo_labs_google_bulk_traffic_estimation", "live")]
    assert (r.price_per_request_usd, r.price_per_item_usd) == (0.012, 0.00012)
    assert r.max_items_per_request == 250
