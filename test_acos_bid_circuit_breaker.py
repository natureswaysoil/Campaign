from unittest.mock import patch

import server_with_bids


def test_acos_circuit_breaker_never_raises_bad_campaign():
    with patch.object(server_with_bids, "ACOS_MIN_SPEND", 20.0), patch.object(server_with_bids, "ACOS_CEILING", 0.38):
        bid, active, reason = server_with_bids._acos_protected_bid(
            daypart_bid=1.15,
            suggested_bid=1.00,
            metrics={"spend": 80.0, "sales": 40.0},
        )
    assert active is True
    assert reason == "acos_above_ceiling"
    assert bid == 0.5
    assert bid < 1.0


def test_acos_circuit_breaker_caps_zero_sales_more_aggressively():
    bid, active, reason = server_with_bids._acos_protected_bid(
        daypart_bid=0.80,
        suggested_bid=1.00,
        metrics={"spend": 25.0, "sales": 0.0},
    )
    assert active is True
    assert reason == "zero_sales"
    assert bid == 0.35


def test_healthy_campaign_keeps_daypart_bid():
    bid, active, reason = server_with_bids._acos_protected_bid(
        daypart_bid=0.80,
        suggested_bid=0.70,
        metrics={"spend": 40.0, "sales": 160.0},
    )
    assert (bid, active, reason) == (0.80, False, None)

def test_live_retune_fails_closed_without_acos_cache():
    import json
    from unittest.mock import MagicMock

    client = MagicMock()
    client.post.return_value = {"adGroups": []}
    with (
        patch.object(server_with_bids, "AmazonAdsClient", return_value=client),
        patch.object(server_with_bids.server.optimizer_core, "_get_cached_dashboard_summary", return_value=(None, {})),
    ):
        client.list_campaigns.return_value = [{"campaignId": "c1", "state": "ENABLED"}]
        client.list_ad_groups.return_value = [{
            "campaignId": "c1", "adGroupId": "a1", "state": "ENABLED", "defaultBid": .20,
        }]
        response = server_with_bids.api_retune_existing_bids({
            "apply_live": True, "campaign_id": "c1", "ad_group_id": "a1",
            "expected_current_bid": .20, "approved_bid": .19,
        }, None, "secret-token")
    payload = json.loads(response.body)
    assert response.status_code == 503
    assert payload["retryable"] is True
    client.put.assert_not_called()
def test_amazon_update_outcome_counts_partial_failures():
    response = {"adGroups": {"success": [{"adGroupId": "1"}], "error": [{"adGroupId": "2"}]}}
    assert server_with_bids._amazon_update_outcome(response, 2) == (1, 1)


def test_amazon_update_outcome_does_not_assume_ambiguous_response_succeeded():
    assert server_with_bids._amazon_update_outcome({}, 3) == (0, 0)


def test_prime_uses_high_amazon_recommendation_only_with_healthy_fresh_acos():
    recommendation = {"suggested": 1.20, "high": 1.65}
    assert server_with_bids._competitive_prime_bid(recommendation, {"spend": 30, "sales": 100}, True) == 1.65
    assert server_with_bids._competitive_prime_bid(recommendation, {"spend": 31, "sales": 100}, True) is None
    assert server_with_bids._competitive_prime_bid(recommendation, {"spend": 30, "sales": 100}, False) is None
    assert server_with_bids._competitive_prime_bid(recommendation, {"spend": 5, "sales": 100}, True) is None
    assert server_with_bids._competitive_prime_bid({"suggested": 1.20}, {"spend": 30, "sales": 100}, True) is None


def test_over_target_blocks_increase_before_reduction_threshold():
    bid, _, _ = server_with_bids._acos_protected_bid(
        daypart_bid=1.50, suggested_bid=1.25, metrics={"spend": 10, "sales": 25}, current_bid=1.00,
    )
    assert bid == 1.00
