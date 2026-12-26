"""Cloud Run entrypoint with live dayparting bid controls.

Imports server.py first so all dashboard, campaign-launch, search-term, and optimizer
routes are registered, then adds the live bid-retune route that server.py expected.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from safety import live_requested
from automation_store import GCSState
from keyword_dayparting import retune_keywords
from profit_guard import apply_isolated_bids, recovery_bid
from amazon_results import batch_outcome
from typing import Any, Dict, Optional

from fastapi import Body, Header
from fastapi.responses import JSONResponse

import server
from server import app  # noqa: F401 - importing server registers the main app/routes
from optimize_campaigns import AmazonAdsClient, verify_internal_token
from budget_dayparting import budget_protection_status, get_budget_protection_mode


logger = logging.getLogger(__name__)
BASELINE_BIDS_FILE = Path(os.getenv("DAYPARTING_BASELINE_BIDS_FILE", "/tmp/dayparting_baseline_bids.json"))
from optimizer_settings import bid_settings
_SETTINGS = bid_settings()
MIN_BID, MAX_BID = _SETTINGS.minimum, _SETTINGS.maximum
PROTECT_MULTIPLIER, TAPER_MULTIPLIER, PRIME_MULTIPLIER = _SETTINGS.protect, _SETTINGS.taper, _SETTINGS.prime
ACOS_CEILING, ACOS_MIN_SPEND = min(.30, _SETTINGS.acos_ceiling), _SETTINGS.min_spend
ACOS_REDUCE_MULTIPLIER = _SETTINGS.reduce
ACOS_SEVERE_MULTIPLIER = _SETTINGS.severe
ACOS_ZERO_SALES_MULTIPLIER = _SETTINGS.zero_sales


def _clamp_bid(value: float) -> float:
    return round(max(MIN_BID, min(MAX_BID, float(value))), 2)


def _acos_protected_bid(
    daypart_bid: float,
    suggested_bid: float,
    metrics: Dict[str, Any],
    current_bid: Optional[float] = None,
) -> tuple[float, bool, Optional[str]]:
    """Cap inefficient campaigns below Amazon's suggestion; never raise them."""
    spend = float(metrics.get("spend") or 0.0)
    sales = float(metrics.get("sales") or 0.0)
    if current_bid is not None and spend > 0 and (sales <= 0 or spend / sales > ACOS_CEILING):
        daypart_bid = min(daypart_bid, current_bid)
    if spend < ACOS_MIN_SPEND:
        return daypart_bid, False, None
    if sales <= 0:
        return min(daypart_bid, _clamp_bid(suggested_bid * ACOS_ZERO_SALES_MULTIPLIER)), True, "zero_sales"
    acos = spend / sales
    if acos <= ACOS_CEILING:
        return daypart_bid, False, None
    multiplier = ACOS_SEVERE_MULTIPLIER if acos >= (ACOS_CEILING * 2.0) else ACOS_REDUCE_MULTIPLIER
    return min(daypart_bid, _clamp_bid(suggested_bid * multiplier)), True, "acos_above_ceiling"

def _load_baseline_bids() -> Dict[str, float]:
    if os.getenv("AUTOMATION_STATE_BUCKET"):
        return GCSState("ad-group-baselines").read().get("baselines", {})
    try:
        if BASELINE_BIDS_FILE.exists():
            data = json.loads(BASELINE_BIDS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): float(v) for k, v in data.items() if v not in (None, "")}
    except Exception:
        pass
    return {}


def _save_baseline_bids(data: Dict[str, float]) -> None:
    if os.getenv("AUTOMATION_STATE_BUCKET"):
        GCSState("ad-group-baselines").save({"baselines": data})
        return
    if os.getenv("K_SERVICE"):
        raise RuntimeError("Durable state required for bid baselines")
    try:
        BASELINE_BIDS_FILE.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    except Exception:
        # Non-fatal: Cloud Run /tmp is best-effort. The route still returns its preview.
        pass


def _target_bid_from_baseline(base_bid: float, mode: str) -> float:
    if mode == "PROTECT":
        return _clamp_bid(base_bid * PROTECT_MULTIPLIER)
    if mode == "TAPER":
        return _clamp_bid(base_bid * TAPER_MULTIPLIER)
    return _clamp_bid(base_bid * PRIME_MULTIPLIER)


def _competitive_prime_bid(recommendation, metrics, metrics_fresh):
    """Use the high end of Amazon's recommendation only with observed efficiency."""
    high = float(recommendation.get("high") or 0)
    suggested = float(recommendation.get("suggested") or 0)
    spend = float(metrics.get("spend") or 0)
    sales = float(metrics.get("sales") or 0)
    if (metrics_fresh and high >= suggested > 0 and spend >= ACOS_MIN_SPEND
            and sales > 0 and spend / sales <= ACOS_CEILING):
        return high
    return None


def _sales_accelerator_bid_multipliers() -> Dict[str, float]:
    try:
        state = GCSState("sales-accelerator").read()
        return {
            str(cid): float(multiplier)
            for cid, multiplier in (state.get("bid_multipliers") or {}).items()
        }
    except Exception:
        return {}


def _daypart_restore_records() -> Dict[str, Any]:
    """Pre-night bids recorded by the write guard; without them bids simply stay lower."""
    if not os.getenv("AUTOMATION_STATE_BUCKET"):
        return {}
    try:
        records = GCSState("profit-write-guard").read().get("daypart_restore", {})
        return records if isinstance(records, dict) else {}
    except Exception as exc:
        logger.warning("Night bid records unavailable: %s", type(exc).__name__)
        return {}


def _recover_legacy_bids(client, ad_groups, baseline, recommendations, mode) -> None:
    """Optional repair: a failure here must never stop normal retuning."""
    if not os.getenv("AUTOMATION_STATE_BUCKET"):
        return
    import legacy_bid_recovery as legacy
    from optimize_campaigns import load_products, normalized_product
    try:
        legacy.run_once(client, ad_groups, baseline, recommendations,
                        lambda: [normalized_product(row) for row in load_products()],
                        server._sanitize_name, _target_bid_from_baseline)
        if mode == "PRIME":
            legacy.raise_pending_targets(client)
    except Exception as exc:
        logger.warning("Legacy bid recovery deferred: %s", type(exc).__name__)


def _amazon_update_outcome(response: Dict[str, Any], submitted: int) -> tuple[int, int]:
    """Return per-item success/error counts from Amazon Ads v3 batch responses."""
    if submitted <= 0:
        return 0, 0
    body = response.get("adGroups", response) if isinstance(response, dict) else {}
    if not isinstance(body, dict):
        return 0, submitted
    successes = body.get("success")
    errors = body.get("error") or body.get("errors")
    success_count = len(successes) if isinstance(successes, list) else None
    error_count = len(errors) if isinstance(errors, list) else 0
    if success_count is None:
        success_count = max(0, submitted - error_count) if errors is not None else 0
    return min(submitted, success_count), min(submitted, error_count)
@app.post("/api/retune-existing-bids")
def api_retune_existing_bids(
    payload: Dict[str, Any] = Body(default={}),
    authorization: Optional[str] = Header(default=None),
    x_daily_optimizer_token: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Apply dayparting to active ad group default bids.

    - Before 10am ET: sets ad group bids to about 35% of their saved baseline.
    - 10am-8:59pm ET: restores/raises to prime-time pressure.
    - After 9pm ET: tapers to about 45% of baseline.

    The first live run saves the current ad group bids as the baseline so repeated
    scheduler runs do not keep compounding bids lower and lower.
    """
    verify_internal_token(authorization, x_daily_optimizer_token)
    return retune_existing_bids(payload)


def _manual_bid_amount(value):
    if type(value) not in (int, float):
        raise ValueError("Expected numeric bid amounts")
    if not math.isfinite(value) or value <= 0 or round(value, 2) != value:
        raise ValueError("Expected positive bid amounts in cents")
    return value


def _apply_manual_bid(client, update, expected_bid, approved_bid):
    from profit_guard import GuardBlocked, guarded_write

    endpoint = '/sp/adGroups'
    try:
        result = guarded_write(
            client, 'PUT', endpoint, {'adGroups': [update]},
            lambda prepared: client._request_raw('PUT', endpoint, prepared),
            approved_ad_group_bids=(expected_bid, approved_bid),
        )
    except GuardBlocked as exc:
        return JSONResponse({'success': False, 'status': 'safety_hold', 'reason': str(exc)}, status_code=409)
    except Exception:
        return JSONResponse({'success': False, 'status': 'unconfirmed_bid_update'}, status_code=502)
    try:
        acknowledged = batch_outcome(result, 'adGroups', 1)['accepted'] == 1
        groups = client.list_ad_groups(update['campaignId'])
        matches = [group for group in groups if str(group.get('adGroupId')) == update['adGroupId']
                   and str(group.get('campaignId')) == update['campaignId']]
        verified = len(matches) == 1 and float(matches[0]['defaultBid']) == approved_bid
    except Exception:
        verified = acknowledged = False
    success = acknowledged and verified
    return JSONResponse({
        'success': success, 'status': 'verified' if success else 'unconfirmed_bid_update',
        'campaignId': update['campaignId'], 'adGroupId': update['adGroupId'],
        'previousBid': expected_bid, 'approvedBid': approved_bid, 'readbackMatched': verified,
    }, status_code=200 if success else 502)


def retune_existing_bids(payload, *, scheduled_metrics=None):
    """Retune using a scheduler-validated report snapshot when provided internally."""
    apply_live = live_requested(payload)
    reset_baseline = bool(payload.get("reset_baseline", False))
    scheduled = scheduled_metrics is not None
    campaign_id_filter = str(payload.get("campaign_id") or "").strip()
    ad_group_id_filter = str(payload.get("ad_group_id") or "").strip()
    scoped = bool(ad_group_id_filter)
    manual_live = apply_live and not scheduled
    if (scoped and not campaign_id_filter) or (manual_live and (not scoped or reset_baseline)):
        return JSONResponse({"error": True, "message": "Select one campaign and ad group for live retune without resetting baselines."}, status_code=422)
    try:
        max_results = max(1, min(int(payload.get("max_results", 25)), 100))
        if manual_live:
            expected_bid = _manual_bid_amount(payload.get("expected_current_bid"))
            approved_bid = _manual_bid_amount(payload.get("approved_bid"))
    except (TypeError, ValueError, OverflowError):
        return JSONResponse({"error": True, "message": "Invalid result limit or bid amounts."}, status_code=422)

    try:
        client = AmazonAdsClient()
        status = budget_protection_status()
        mode = get_budget_protection_mode()

        active_campaigns = {str(c["campaignId"]) for c in client.list_campaigns()
                            if str(c.get("state", "")).upper() == "ENABLED"}
        groups = client.list_ad_groups(campaign_id_filter) if campaign_id_filter else client.list_ad_groups()
        ad_groups = [g for g in groups if str(g.get("campaignId")) in active_campaigns
                     and (not campaign_id_filter or str(g.get("campaignId")) == campaign_id_filter)
                     and (not scoped or (str(g.get("adGroupId")) == ad_group_id_filter
                                         and str(g.get("state", "")).upper() == "ENABLED"))]
        if scoped and len(ad_groups) != 1:
            return JSONResponse({"error": True, "message": "Enabled campaign and ad group match not found."}, status_code=404)
        if not scheduled:
            ad_groups = ad_groups[:max_results]
        baseline = {} if reset_baseline else _load_baseline_bids()

        if scheduled_metrics is None:
            _, campaign_metrics = server.optimizer_core._get_cached_dashboard_summary()
            cache = server.optimizer_core._dash_summary_cache
            metrics_fresh = 0 <= time.time() - cache.get("ts", 0) < server.optimizer_core._DASH_SUMMARY_TTL
        else:
            campaign_metrics = scheduled_metrics
            metrics_fresh = True
        campaign_metrics = campaign_metrics or {}
        if apply_live and (not campaign_metrics or not metrics_fresh
                           or (manual_live and not campaign_metrics.get(campaign_id_filter))):
            return JSONResponse({
                "error": True,
                "message": "Live retuning blocked: ACOS campaign metrics cache is unavailable or stale.",
                "retryable": True,
            }, status_code=503)

        recommendations: Dict[str, Dict[str, Any]] = {}
        recommendation_errors = 0
        sales_multipliers = _sales_accelerator_bid_multipliers()
        # Manual single-ad-group approvals keep comparing against the live bid only.
        restore_records = {} if scoped else _daypart_restore_records()

        def fetch_recommendation(ad_group: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
            ad_group_id = str(ad_group.get("adGroupId") or "")
            campaign_id = str(ad_group.get("campaignId") or "")
            return ad_group_id, client.get_ad_group_bid_recommendation(ad_group_id, campaign_id)

        with ThreadPoolExecutor(max_workers=min(5, max(1, len(ad_groups)))) as executor:
            futures = [executor.submit(fetch_recommendation, row) for row in ad_groups]
            for future in as_completed(futures):
                try:
                    ad_group_id, recommendation = future.result()
                    recommendations[ad_group_id] = recommendation or {}
                except Exception:
                    recommendation_errors += 1

        if apply_live and scheduled:
            _recover_legacy_bids(client, ad_groups, baseline, recommendations, mode)
            restore_records = _daypart_restore_records()

        preview = []
        updates = []
        for ad_group in ad_groups:
            ad_group_id = str(ad_group.get("adGroupId") or "")
            if not ad_group_id:
                continue
            current_bid = float(ad_group.get("defaultBid") or payload.get("fallback_bid", 0.75))
            # May rise back to the pre-night bid; never above it without evidence.
            recovery = recovery_bid(restore_records, "/sp/adGroups", ad_group_id, current_bid)
            if reset_baseline or ad_group_id not in baseline:
                baseline[ad_group_id] = recovery
            recommendation = recommendations.get(ad_group_id, {})
            suggested_bid = float(recommendation.get("suggested") or 0.0)
            base_bid = suggested_bid or float(baseline.get(ad_group_id) or current_bid)
            bid_source = "amazon_suggested_bid" if suggested_bid else "baseline_fallback"
            campaign_id = str(ad_group.get("campaignId") or "")
            sales_multiplier = float(sales_multipliers.get(campaign_id, 1.0))
            metrics = campaign_metrics.get(campaign_id, {})
            competitive_bid = _competitive_prime_bid(recommendation, metrics, metrics_fresh) if mode == "PRIME" else None
            daypart_bid = _clamp_bid(_target_bid_from_baseline(base_bid, mode) * sales_multiplier)
            if competitive_bid is not None:
                daypart_bid = _clamp_bid(competitive_bid)
                bid_source = "amazon_recommended_range_high"
            new_bid, circuit_breaker_active, adjustment_reason = _acos_protected_bid(
                daypart_bid, base_bid, metrics, current_bid=recovery
            )
            if not metrics or not metrics_fresh:
                new_bid = min(new_bid, recovery)
                adjustment_reason = "missing_or_stale_metrics_no_increase"
            spend = float(metrics.get("spend") or 0.0)
            sales = float(metrics.get("sales") or 0.0)
            acos = (spend / sales) if sales > 0 else None
            row = {
                "adGroupId": ad_group_id,
                "campaignId": campaign_id,
                "currentBid": round(current_bid, 2),
                "baselineBid": round(base_bid, 2),
                "bidSource": bid_source,
                "amazonSuggestedBid": round(suggested_bid, 2) if suggested_bid else None,
                "amazonRecommendedHigh": recommendation.get("high"),
                "daypartBid": daypart_bid,
                "newBid": new_bid,
                "mode": mode,
                "salesMultiplier": sales_multiplier,
                "spend": round(spend, 2),
                "sales": round(sales, 2),
                "acos": round(acos, 4) if acos is not None else None,
                "acosCircuitBreaker": circuit_breaker_active,
                "adjustmentReason": adjustment_reason,
            }
            preview.append(row)
            if abs(new_bid - current_bid) >= 0.01:
                update_row = {"adGroupId": ad_group_id, "defaultBid": new_bid}
                if campaign_id:
                    update_row["campaignId"] = campaign_id
                updates.append(update_row)

        if scoped:
            from profit_guard import bid_preflight

            proposal = preview[0]
            current = proposal['currentBid']
            if not updates:
                return JSONResponse({'success': not manual_live, 'status': 'no_change', 'dry_run': not manual_live, 'preview': preview},
                                    status_code=409 if manual_live else 200)
            update = updates[0]
            check = bid_preflight(client, '/sp/adGroups', update)
            prepared = check.get('prepared') or {}
            eligible_bid = prepared.get('defaultBid')
            proposal.update(
                eligibleBid=eligible_bid,
                economicCpcCap=check.get('economic_cpc_cap'),
                configuredBidCap=check.get('configured_default_bid_cap'),
                policyTargetAcos=check.get('policy_target_acos'),
                acosCeiling=ACOS_CEILING,
                eligibilityReason=check.get('reason') or check.get('ceiling_reason') or
                ('guard_would_pause_ad_group' if prepared.get('state') == 'PAUSED' else None),
            )
            if not manual_live:
                return JSONResponse({'success': True, 'dry_run': True, 'preview': preview})
            if expected_bid != current or approved_bid != eligible_bid:
                return JSONResponse({'success': False, 'status': 'approval_mismatch', 'preview': preview}, status_code=409)
            return _apply_manual_bid(client, update, expected_bid, approved_bid)

        if apply_live:
            _save_baseline_bids(baseline)

        keyword_result = retune_keywords(
            client,
            ad_groups,
            campaign_metrics if metrics_fresh else {},
            mode,
            apply_live,
            _target_bid_from_baseline,
            _acos_protected_bid,
            campaign_multipliers=sales_multipliers,
            restore_records=restore_records,
        )
        group_result = apply_isolated_bids(client, '/sp/adGroups', updates, apply_live=apply_live, daypart=mode)
        applied_count = group_result['accepted']
        update_error_count = group_result['failed']
        counts = {name: group_result.get(name, 0) + keyword_result.get(name, 0)
                  for name in ('blocked', 'accepted', 'rejected', 'unconfirmed', 'busy')}
        failed = counts['rejected'] + counts['unconfirmed'] + counts['busy']
        api_response = {}
        return JSONResponse({
            "success": not failed,
            "status": "execution_failure" if counts["rejected"] or counts["unconfirmed"] else "lock_busy" if failed else "safety_hold" if counts['blocked'] else "completed",
            "bid_outcomes": counts,
            "ad_group_outcomes": group_result,
            "keyword_dayparting": keyword_result,
            "dry_run": not apply_live,
            "mode": mode,
            "budget_protection": status,
            "ad_groups_seen": len(ad_groups),
            "updates_needed": len(updates),
            "updates_applied": applied_count,
            "update_errors": update_error_count,
            "acos_circuit_breakers": sum(1 for row in preview if row.get("acosCircuitBreaker")),
            "acos_ceiling": ACOS_CEILING,
            "acos_min_spend": ACOS_MIN_SPEND,
            "baseline_count": len(baseline),
            "metrics_available": bool(campaign_metrics),
            "recommendation_errors": recommendation_errors,
            "sales_accelerator_multipliers": sales_multipliers,
            "reset_baseline": reset_baseline,
            "preview": preview[:max_results],
            "amazon_response": api_response,
        }, status_code=502 if failed else 200)
    except Exception as exc:
        return JSONResponse({"error": True, "message": str(exc)}, status_code=500)
