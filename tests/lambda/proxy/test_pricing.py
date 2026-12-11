import json
import os
import time
from datetime import UTC, datetime, timedelta

import boto3
import pricing
import pricing_refresh
import pytest
from conftest import litellm_raw_from_catalog
from pricing import DEFAULT_PRICING, compute_cost
from pricing_store import PRICING_OBJECT_KEY, load_live_object, save_live_catalog


def _set_live(catalog: dict) -> None:
    """Write a live catalog to S3 and force the pricing cache to re-read it."""
    save_live_catalog(
        boto3.client("s3", region_name="us-east-1"), catalog, {"entry_count": len(catalog)}
    )
    pricing.invalidate_cache()


# Auto-refresh helpers (conftest turns auto-refresh off; tests opt in via _stub_litellm).
SONNET = "us.anthropic.claude-sonnet-4-6"
_SONNET_AT_7 = {SONNET: {"standard": {"input_usd_micros_per_1k": 7, "output_usd_micros_per_1k": 7}}}
_BASE_INPUT = DEFAULT_PRICING[SONNET]["standard"]["input_usd_micros_per_1k"]


def _stub_litellm(monkeypatch, factor: float = 1.0, fail: bool = False) -> list:
    """Enable auto-refresh and stub the litellm fetch; return the list of fetch calls."""
    monkeypatch.setattr(pricing, "_PRICING_MAX_AGE", 86400.0)
    calls = []

    def fetch():
        calls.append(1)
        if fail:
            raise RuntimeError("litellm down")
        return litellm_raw_from_catalog(DEFAULT_PRICING, factor)

    monkeypatch.setattr(pricing_refresh, "fetch_litellm", fetch)
    return calls


def _write(catalog: dict, fetched_at: str | None) -> None:
    meta = {"entry_count": len(catalog)}
    if fetched_at is not None:
        meta["fetched_at"] = fetched_at
    save_live_catalog(boto3.client("s3", region_name="us-east-1"), catalog, meta)
    pricing.invalidate_cache()


def _ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _sonnet_input_cost() -> int:
    return compute_cost(SONNET, "standard", 1000, 0, 0, 0)[0]


# ---------------------------------------------------------------------------
# compute_cost math — driven through the live S3 catalog (ported from the old
# PRICING_JSON env-override tests).
# ---------------------------------------------------------------------------


def test_compute_cost_standard_rounding_and_components(pricing_bucket):
    _set_live(
        {
            "m": {
                "standard": {
                    "input_usd_micros_per_1k": 3000,
                    "output_usd_micros_per_1k": 15000,
                    "cache_read_input_usd_micros_per_1k": 1000,
                    "cache_write_input_usd_micros_per_1k": 2000,
                },
            }
        }
    )
    total, components, fallback_applied, fallback_dimensions, _ = compute_cost(
        model_id="m",
        service_tier="standard",
        input_tokens=1001,
        output_tokens=500,
        cache_read_input_tokens=1000,
        cache_write_input_tokens=250,
    )
    assert components["input_usd_micros"] == 3003
    assert components["output_usd_micros"] == 7500
    assert components["cache_read_input_usd_micros"] == 1000
    assert components["cache_write_input_usd_micros"] == 500
    assert total == 12003
    assert fallback_applied is False
    assert fallback_dimensions == []


_STANDARD = {"input_usd_micros_per_1k": 1000, "output_usd_micros_per_1k": 2000}
_FLEX = {"input_usd_micros_per_1k": 500, "output_usd_micros_per_1k": 1000}


def test_compute_cost_bills_the_reported_tier(pricing_bucket):
    _set_live({"m": {"standard": _STANDARD, "flex": _FLEX}})
    total, _, fallback_applied, _, _ = compute_cost("m", "flex", 1000, 1000, 0, 0)
    assert total == 1500
    assert fallback_applied is False


def test_missing_tier_falls_back_to_model_standard(pricing_bucket, caplog):
    _set_live({"m": {"standard": _STANDARD, "flex": _FLEX}})
    with caplog.at_level("WARNING"):
        total, _, fallback_applied, fallback_dimensions, _ = compute_cost(
            "m", "reserved", 1000, 1000, 0, 0
        )
    assert total == 3000  # the model's Standard rate, not the Opus-tier fallback
    assert fallback_applied is True
    assert fallback_dimensions == ["service_tier"]
    warning = json.loads(next(r.message for r in caplog.records if "pricing_fallback" in r.message))
    assert warning == {
        "event": "pricing_fallback_rate",
        "model_id": "m",
        "service_tier": "reserved",
        "dimension": "service_tier",
    }


def test_malformed_live_catalog_falls_back_to_default(pricing_bucket):
    from pricing import DEFAULT_PRICING

    _set_live({"m": {"standard": None}})
    mid = "us.anthropic.claude-sonnet-4-6"
    cost, _, _, _, _ = compute_cost(mid, "standard", 1000, 0, 0, 0)
    assert cost == DEFAULT_PRICING[mid]["standard"]["input_usd_micros_per_1k"]
    assert pricing._PRICING_CACHE_TTL == pricing._PRICING_RETRY_TTL


def test_normalize_pricing_map_defaults_cache_rates_and_skips_models_without_standard():
    from pricing import _normalize_pricing_map

    normalized = _normalize_pricing_map(
        {"m": {"standard": _STANDARD}, "no_std": {"flex": _FLEX}, "old": {"on_demand": _STANDARD}}
    )
    assert list(normalized) == ["m"]  # the others bill as unknown models
    assert list(normalized["m"]) == ["standard"]  # absent Flex/Priority is normal
    assert normalized["m"]["standard"]["cache_read_input_usd_micros_per_1k"] == 2000


# ---------------------------------------------------------------------------
# DEFAULT_PRICING fallback path (no live catalog object present)
# ---------------------------------------------------------------------------


def test_compute_cost_fallback_for_unknown_model():
    total, _, fallback_applied, fallback_dimensions, _ = compute_cost(
        model_id="unknown.model",
        service_tier="standard",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_input_tokens=1000,
        cache_write_input_tokens=1000,
    )
    assert total == 240000
    assert fallback_applied is True
    assert "model_id" in fallback_dimensions


def test_active_model_ids_in_default_pricing():
    """Active in-use model IDs must be priced (not fallback-dependent)."""
    from pricing import _FALLBACK_RATES, DEFAULT_PRICING

    active_ids = [
        "us.anthropic.claude-sonnet-4-6",
        "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "global.anthropic.claude-sonnet-4-6",
    ]
    fallback_input = _FALLBACK_RATES["input_usd_micros_per_1k"]
    for mid in active_ids:
        assert mid in DEFAULT_PRICING, f"{mid!r} missing from DEFAULT_PRICING"
        rate = DEFAULT_PRICING[mid]["standard"]["input_usd_micros_per_1k"]
        assert rate < fallback_input, f"{mid!r} rate equals fallback (missing real entry?)"
        assert rate > 0, f"{mid!r} has zero input rate"


def test_compute_cost_litellm_known_model_math():
    """Spot-check conversion: anthropic.claude-3-5-sonnet-20241022-v2:0 at litellm rates.

    litellm: $3/1M input, $15/1M output = 3_000 / 15_000 µUSD/1k.
    1000 input + 1000 output → 3_000 + 15_000 = 18_000 µUSD total.
    Update the expected values if litellm upstream changes the rate.
    """
    total, components, fallback_applied, _, _ = compute_cost(
        model_id="anthropic.claude-3-5-sonnet-20241022-v2:0",
        service_tier="standard",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_input_tokens=0,
        cache_write_input_tokens=0,
    )
    assert fallback_applied is False
    assert components["input_usd_micros"] == 3_000
    assert components["output_usd_micros"] == 15_000
    assert total == 18_000


# ---------------------------------------------------------------------------
# Live-catalog source resolution + cache behavior
# ---------------------------------------------------------------------------


def test_live_catalog_overrides_default(pricing_bucket):
    _set_live(
        {
            "us.anthropic.claude-sonnet-4-6": {
                "standard": {"input_usd_micros_per_1k": 1, "output_usd_micros_per_1k": 1},
            }
        }
    )
    total, _, fallback_applied, _, _ = compute_cost(
        model_id="us.anthropic.claude-sonnet-4-6",
        service_tier="standard",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_input_tokens=0,
        cache_write_input_tokens=0,
    )
    assert fallback_applied is False
    assert total == 2  # 1 + 1 from the live override, not the baked-in rate


def test_absent_live_catalog_uses_default(pricing_bucket):
    # Bucket exists, no object → authoritative-absent → DEFAULT_PRICING.
    _, _, fallback_applied, _, _ = compute_cost(
        model_id="us.anthropic.claude-sonnet-4-6",
        service_tier="standard",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_input_tokens=0,
        cache_write_input_tokens=0,
    )
    assert fallback_applied is False  # priced from DEFAULT_PRICING


def test_cache_reused_within_ttl_then_reread_after_invalidate(pricing_bucket):
    s3 = boto3.client("s3", region_name="us-east-1")

    def model_rates(rate):
        return {
            "x": {
                "standard": {"input_usd_micros_per_1k": rate, "output_usd_micros_per_1k": rate},
            }
        }

    _set_live(model_rates(1000))
    first, _, _, _, _ = compute_cost("x", "standard", 1000, 1000, 0, 0)
    assert first == 2000
    # Change S3 WITHOUT invalidating → cached value still served.
    save_live_catalog(s3, model_rates(9000), {"entry_count": 1})
    cached, _, _, _, _ = compute_cost("x", "standard", 1000, 1000, 0, 0)
    assert cached == first
    # After invalidate, the new rates are read.
    pricing.invalidate_cache()
    fresh, _, _, _, _ = compute_cost("x", "standard", 1000, 1000, 0, 0)
    assert fresh == 18000


def test_corrupt_live_catalog_falls_back_to_default(pricing_bucket):
    boto3.client("s3", region_name="us-east-1").put_object(
        Bucket=os.environ["PRICING_BUCKET"], Key=PRICING_OBJECT_KEY, Body=b"not json"
    )
    pricing.invalidate_cache()
    _, _, fallback_applied, _, _ = compute_cost(
        model_id="us.anthropic.claude-sonnet-4-6",
        service_tier="standard",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_input_tokens=0,
        cache_write_input_tokens=0,
    )
    assert fallback_applied is False  # DEFAULT_PRICING used despite the corrupt object
    # Corrupt/transient → short retry TTL so a later good refresh isn't masked for 60s.
    assert pricing._PRICING_CACHE_TTL == pricing._PRICING_RETRY_TTL


def test_transient_s3_error_falls_back_and_short_retry(monkeypatch):
    from botocore.exceptions import ClientError

    class _FakeS3:
        def get_object(self, **kwargs):
            raise ClientError({"Error": {"Code": "InternalError"}}, "GetObject")

    monkeypatch.setattr(pricing, "get_s3", lambda: _FakeS3())
    pricing.invalidate_cache()
    _, _, fallback_applied, _, _ = compute_cost(
        model_id="us.anthropic.claude-sonnet-4-6",
        service_tier="standard",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_input_tokens=0,
        cache_write_input_tokens=0,
    )
    assert fallback_applied is False  # DEFAULT used on a transient (non-absent) S3 error
    assert pricing._PRICING_CACHE_TTL == pricing._PRICING_RETRY_TTL


def test_compute_cost_mantle_namespaced_model(pricing_bucket):
    """mantle/openai.gpt-5.6-luna prices from the catalog, not the Opus-tier fallback."""
    total, components, fallback_applied, fallback_dimensions, rates = compute_cost(
        model_id="mantle/openai.gpt-5.6-luna",
        service_tier="standard",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_input_tokens=0,
        cache_write_input_tokens=0,
    )
    # litellm: $0.22/1M input, $1.32/1M output → 220 / 1_320 µUSD per 1k.
    assert rates["input_usd_micros_per_1k"] == 220
    assert rates["output_usd_micros_per_1k"] == 1320
    assert total == 1540
    assert fallback_applied is False
    assert fallback_dimensions == []
    assert components["output_usd_micros"] == 1320


def test_bare_mantle_model_id_falls_back(pricing_bucket):
    """The wire ID is NOT a catalog key — billing must go through pricing_model_id.

    This pins the failure mode the mantle/ namespace exists to make visible: billing a
    Responses call by its bare wire ID misses the catalog entirely. (A mantle-only model:
    some, like openai.gpt-5.6-luna, are also priced under bedrock_converse.)
    """
    _, _, fallback_applied, fallback_dimensions, _ = compute_cost(
        model_id="openai.gpt-oss-120b",
        service_tier="standard",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_input_tokens=0,
        cache_write_input_tokens=0,
    )
    assert fallback_applied is True
    assert "model_id" in fallback_dimensions


def test_dual_provider_model_keeps_distinct_rates():
    """openai.gpt-6-sol exists on BOTH providers at different rates.

    A flat merge of bedrock_mantle into the Converse namespace would silently re-price the
    Converse entry (+10%) depending on dict order. Guard both sides.
    """
    from pricing import DEFAULT_PRICING

    converse = DEFAULT_PRICING["openai.gpt-6-sol"]["standard"]
    mantle = DEFAULT_PRICING["mantle/openai.gpt-6-sol"]["standard"]
    assert converse["input_usd_micros_per_1k"] == 2000
    assert converse["output_usd_micros_per_1k"] == 10000
    assert mantle["input_usd_micros_per_1k"] == 2200
    assert mantle["output_usd_micros_per_1k"] == 11000


def test_mantle_family_priced_and_not_region_derived():
    from pricing import _FALLBACK_RATES, DEFAULT_PRICING

    mantle_ids = [m for m in DEFAULT_PRICING if m.startswith("mantle/")]
    assert len(mantle_ids) == 33
    fallback_input = _FALLBACK_RATES["input_usd_micros_per_1k"]
    for mid in mantle_ids:
        assert DEFAULT_PRICING[mid]["standard"]["input_usd_micros_per_1k"] < fallback_input
    # mantle does not support geo/global inference profiles — no phantom regional IDs.
    assert not [m for m in DEFAULT_PRICING if m.startswith(("us.mantle/", "global.mantle/"))]


# ---------------------------------------------------------------------------
# The mantle route feeding compute_cost: the whole point of the fix is what the
# request COSTS, so assert dollars, not just the intermediate usage dict.
# ---------------------------------------------------------------------------


def _mantle_cost(raw_usage: dict) -> tuple[int, int]:
    """Return (billable_input_tokens, usd_micros) for a Responses-shaped usage payload."""
    from bedrock import normalize_usage
    from mantle import USAGE_KEY_MAP, _flatten_usage, _to_exclusive_input

    usage = _to_exclusive_input(normalize_usage(_flatten_usage(raw_usage), USAGE_KEY_MAP))
    total, _, _, _, _ = compute_cost(
        model_id="luna",
        service_tier="standard",
        input_tokens=usage["input_tokens"],
        output_tokens=usage["output_tokens"],
        cache_read_input_tokens=usage["cache_read_input_tokens"],
        cache_write_input_tokens=usage["cache_write_input_tokens"],
    )
    return usage["input_tokens"], total


def test_a_cached_responses_request_costs_less_than_an_uncached_one(pricing_bucket):
    """Luna's real shape: 3090 of 3092 input tokens cached on the second identical call.

    Before the fix both calls billed all 3092 tokens at the full input rate, so caching
    made requests MORE expensive. Rates below are Luna's published per-token prices scaled
    to micros-per-1k.
    """
    _set_live(
        {
            "luna": {
                "standard": {
                    "input_usd_micros_per_1k": 1100,
                    "output_usd_micros_per_1k": 6600,
                    "cache_read_input_usd_micros_per_1k": 110,
                    "cache_write_input_usd_micros_per_1k": 1375,
                }
            }
        }
    )
    cold_in, cold_cost = _mantle_cost(
        {
            "input_tokens": 3092,
            "input_tokens_details": {"cache_write_tokens": 3090, "cached_tokens": 0},
            "output_tokens": 5,
        }
    )
    warm_in, warm_cost = _mantle_cost(
        {
            "input_tokens": 3092,
            "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 3090},
            "output_tokens": 5,
        }
    )

    # Only two tokens are ever new; the rest is cache traffic.
    assert cold_in == 2 and warm_in == 2

    # The property that was inverted: a hit must be cheaper than a miss.
    assert warm_cost < cold_cost

    # And the hit must be far cheaper than billing all 3092 at the full input rate would be.
    naive_full_rate = (3092 * 1100) // 1000
    assert warm_cost < naive_full_rate


# ---------------------------------------------------------------------------
# Auto-refresh of a stale or absent live catalog.
# ---------------------------------------------------------------------------


def test_fresh_catalog_is_not_refreshed(pricing_bucket, monkeypatch):
    calls = _stub_litellm(monkeypatch)
    _write(_SONNET_AT_7, _ago(0.5))
    assert _sonnet_input_cost() == 7
    assert calls == []


# Stale, absent, or undated (only a hand-edited object lacks fetched_at).
@pytest.mark.parametrize("state", ["stale", "absent", "undated"])
def test_stale_or_absent_catalog_is_refreshed_and_billed_at_new_rates(
    pricing_bucket, monkeypatch, state
):
    calls = _stub_litellm(monkeypatch, factor=2.0)
    if state != "absent":
        _write(_SONNET_AT_7, _ago(2) if state == "stale" else None)
    assert _sonnet_input_cost() == 2 * _BASE_INPUT
    assert len(calls) == 1
    meta = load_live_object(boto3.client("s3", region_name="us-east-1"))["meta"]
    assert datetime.fromisoformat(meta["fetched_at"]) > datetime.now(UTC) - timedelta(minutes=1)


def test_absent_catalog_with_failed_refresh_bills_default(pricing_bucket, monkeypatch):
    calls = _stub_litellm(monkeypatch, fail=True)
    assert _sonnet_input_cost() == _BASE_INPUT
    assert len(calls) == 1
    assert pricing._PRICING_CACHE_TTL == pricing._PRICING_TTL


def test_failed_refresh_keeps_current_rates_and_backs_off(pricing_bucket, monkeypatch):
    calls = _stub_litellm(monkeypatch, fail=True)
    _write(_SONNET_AT_7, _ago(2))
    assert _sonnet_input_cost() == 7  # stale catalog still bills
    assert len(calls) == 1
    pricing.invalidate_cache()  # next cache miss, inside the backoff window
    assert _sonnet_input_cost() == 7
    assert len(calls) == 1
    pricing._AUTO_REFRESH_BLOCKED_UNTIL = time.monotonic() - 1  # backoff over
    pricing.invalidate_cache()
    _sonnet_input_cost()
    assert len(calls) == 2


def test_max_age_zero_disables_auto_refresh(pricing_bucket, monkeypatch):
    calls = _stub_litellm(monkeypatch)
    monkeypatch.setattr(pricing, "_PRICING_MAX_AGE", 0.0)
    _write(_SONNET_AT_7, _ago(30))
    assert _sonnet_input_cost() == 7
    assert calls == []
