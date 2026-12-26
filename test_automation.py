import copy
import json
from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock, patch
import pytest
from fastapi.responses import JSONResponse
from amazon_results import batch_outcome, create_keywords_verified
from ppc_waste_rules import classify_search_terms
from keyword_dayparting import retune_keywords
from server_with_bids import _target_bid_from_baseline, _acos_protected_bid
from optimize_campaigns import AmazonAdsClient
import keyword_dayparting
import scheduled_harvest
import scheduled_bids
import final_server
import extended_server
import server as launch_server
import opportunity_monitor


def test_monitor_waits_for_successful_production_deployment():
    from pathlib import Path
    text = (Path(__file__).parent / '.github/workflows/automation-monitor.yml').read_text()
    triggers = text.split('permissions:', 1)[0]
    assert "  workflow_run:\n    workflows: ['Deploy to Cloud Run']\n    types: [completed]\n    branches: [main]" in triggers
    assert '  push:' not in triggers
    assert "if: github.event_name != 'workflow_run' || github.event.workflow_run.conclusion == 'success'" in text
    assert "cron: '20 * * * *'" in triggers
    assert '  workflow_dispatch:' in triggers


@pytest.mark.parametrize('last_result,failed', [
    ({'success': True}, False),
    ({'success': False}, True),
    ({'error': True}, True),
])
def test_monitor_preserves_apply_failures_while_next_bid_report_is_pending(last_result, failed):
    from scripts.monitor_automation import summarize
    state = {'last_result': last_result, 'report_id': 'next-report', 'requested_at': 10000}
    report = summarize({'profile': {'bid': state}}, now=10468)
    assert report['profiles'][0]['bid']['report_pending'] is True
    assert ('bid latest apply reported failure' in report['alerts']) is failed
    assert 'bid report pending over two hours' not in report['alerts']


class MemoryState:
    def __init__(self):
        self.data = {}
        self.saves = 0
    def read(self):
        return copy.deepcopy(self.data)
    def save(self, state):
        self.data = copy.deepcopy(state)
        self.saves += 1
    @contextmanager
    def locked(self):
        yield self.read()


@pytest.mark.parametrize('term', ['liquid kelp fertilizer', 'dog urine neutralizer', 'humic acid for lawns'])
def test_profitable_core_phrases_are_harvested(term):
    result = classify_search_terms([{'searchTerm': term, 'clicks': 20, 'purchases7d': 4, 'cost': 10, 'sales7d': 100}])
    assert [w['term'] for w in result['winners']] == [term]


@pytest.mark.parametrize('term', ['dog urine neutralizer', 'humic acid for lawns', 'soil'])
def test_protected_losing_terms_not_negated(term):
    result = classify_search_terms([{'searchTerm': term, 'clicks': 30, 'purchases7d': 0, 'cost': 30, 'sales7d': 0}])
    assert not result['negatives'] and not result['winners']


def test_broad_roots_still_not_promoted():
    assert not classify_search_terms([{'searchTerm': 'soil', 'clicks': 20, 'purchases7d': 4, 'cost': 10, 'sales7d': 100}])['winners']


def test_pagination_and_top_level_filter():
    client = AmazonAdsClient.__new__(AmazonAdsClient)
    client.post = MagicMock(side_effect=[{'keywords': [{'keywordId': '1'}], 'nextToken': 'next'}, {'keywords': [{'keywordId': '2'}]}])
    assert len(client.list_keywords('c1')) == 2
    assert client.post.call_args.args[1]['nextToken'] == 'next'
    assert client.post.call_args.args[1]['campaignIdFilter'] == {'include': ['c1']}
    assert 'filters' not in client.post.call_args.args[1]


@pytest.mark.parametrize('response,accepted,failed', [({}, 0, 2),
    ({'keywords': {'success': [{'keywordId': '1'}], 'error': [{'index': 1}]}}, 1, 1),
    ({'keywords': {'success': [{'keywordId': '1'}, {'keywordId': '2'}]}}, 2, 0)])
def test_verified_results(response, accepted, failed):
    result = batch_outcome(response, 'keywords', 2)
    assert (result['accepted'], result['failed']) == (accepted, failed)


def test_keyword_create_batches():
    client = MagicMock()
    client.create_keywords.side_effect = lambda rows: {'keywords': {'success': [{'index': i} for i, _ in enumerate(rows)]}}
    result = create_keywords_verified(client, [{}] * 205)
    assert result['accepted'] == 205
    assert [len(c.args[0]) for c in client.create_keywords.call_args_list] == [100, 100, 5]


def test_dayparting_persists_baseline_without_compounding():
    state = MemoryState()
    current = {'bid': 1.0}
    client = MagicMock()
    client.list_keywords.side_effect = lambda _: [{'keywordId': 'k1', 'adGroupId': 'a1', 'state': 'ENABLED', 'bid': current['bid']}]
    def put(endpoint, payload):
        assert state.data['baselines']['k1'] == 1.0  # saved before Amazon write
        current['bid'] = payload['keywords'][0]['bid']
        return {'keywords': {'success': [{'keywordId': 'k1'}]}}
    client.put.side_effect = put
    with patch.object(keyword_dayparting, 'GCSState', return_value=state):
        values = []
        for mode in ['PROTECT', 'PROTECT', 'PRIME', 'TAPER']:
            result = retune_keywords(client, [{'adGroupId': 'a1', 'campaignId': 'c1'}],
                {'c1': {'spend': 10, 'sales': 100}}, mode, True, _target_bid_from_baseline, _acos_protected_bid)
            values.append(current['bid'])
    assert values == [.35, .35, 1.15, .45]


def test_preview_does_not_write_and_bad_keyword_does_not_raise():
    client = MagicMock()
    client.list_keywords.return_value = [{'keywordId': 'k1', 'adGroupId': 'a1', 'state': 'ENABLED', 'bid': .2}]
    result = retune_keywords(client, [{'adGroupId': 'a1', 'campaignId': 'c1'}],
        {'c1': {'spend': 80, 'sales': 20}}, 'PRIME', False, _target_bid_from_baseline, _acos_protected_bid)
    assert result['preview'][0]['newBid'] <= .2
    client.put.assert_not_called()


def test_report_survives_ticks_and_partial_failure():
    state = MemoryState()
    amazon = MagicMock()
    amazon.request_report.return_value = 'report1'
    amazon.get.side_effect = [{'status': 'PROCESSING'}, {'status': 'COMPLETED', 'url': 'https://example.test/report'}, {'status': 'COMPLETED', 'url': 'https://example.test/report'}]
    amazon.download_binary.return_value = b'[]'
    apply = MagicMock(side_effect=[JSONResponse({'success': False, 'keyword_errors': 1}, status_code=502), JSONResponse({'success': True, 'keywords_created': 1})])
    with patch.object(scheduled_harvest, 'GCSState', return_value=state), patch.object(scheduled_harvest, 'AmazonAdsClient', return_value=amazon), patch.object(scheduled_harvest, 'eastern_day', return_value=date(2026, 10, 1)):
        assert scheduled_harvest.harvest_tick({'apply_live': True}, apply).status_code == 202
        assert state.data['pending']['report_id'] == 'report1'
        assert scheduled_harvest.harvest_tick({'apply_live': True}, apply).status_code == 202
        apply.assert_not_called()
        assert scheduled_harvest.harvest_tick({'apply_live': True}, apply).status_code == 502
        assert 'pending' in state.data
        assert scheduled_harvest.harvest_tick({'apply_live': True}, apply).status_code == 200
        assert 'pending' not in state.data
        assert json.loads(scheduled_harvest.harvest_tick({'apply_live': True}, apply).body)['status'] == 'already_completed'
    amazon.request_report.assert_called_once()
    assert apply.call_count == 2


def test_harvest_verified_rejection_and_retry_deduplicates():
    amazon = MagicMock()
    amazon.list_keywords.return_value = []
    amazon.create_keywords.return_value = {'keywords': {'success': [], 'error': [{'index': 0}]}}
    rows = [{'campaignId': '1', 'adGroupId': '2', 'searchTerm': 'liquid kelp fertilizer', 'clicks': 20, 'purchases7d': 4, 'cost': 10, 'sales7d': 100}]
    with patch.object(final_server, 'load_products', return_value=[{'Product_ID': 'p1', 'Title': 'Example', 'SKU': 'sku'}]), patch.object(extended_server, '_find_existing_launch_campaigns', return_value={'AUTO_DISCOVERY': {'campaignId': '1'}, 'MANUAL_EXACT': {'campaignId': '3'}}), patch.object(extended_server, '_first_ad_group_id', return_value='4'):
        response = final_server.harvest_report_rows({'apply_live': True}, amazon, rows, 'r1', 'start', 'end')
        assert response.status_code == 502
        assert json.loads(response.body)['keywords_created'] == 0
        amazon.list_keywords.return_value = [{'keywordText': 'liquid kelp fertilizer', 'matchType': 'EXACT', 'state': 'ENABLED'}]
        response = final_server.harvest_report_rows({'apply_live': True}, amazon, rows, 'r1', 'start', 'end')
        assert response.status_code == 200
        assert amazon.create_keywords.call_count == 1


def test_scheduled_metrics_request_poll_apply():
    state = MemoryState()
    amazon = MagicMock()
    amazon.request_report.return_value = 'metrics1'
    amazon.get.side_effect = [{'status': 'PROCESSING'}, {'status': 'COMPLETED', 'url': 'https://example.test/report'}]
    amazon.download_binary.return_value = b'[{"campaignId":"c1","cost":10,"sales14d":100}]'
    retune = MagicMock(return_value=JSONResponse({'success': True}))
    with patch.object(scheduled_bids, 'GCSState', return_value=state), patch.object(scheduled_bids.core, 'AmazonAdsClient', return_value=amazon), patch.object(scheduled_bids.core, '_dash_summary_cache', {}):
        assert scheduled_bids.retune_tick({'apply_live': True}, retune).status_code == 202
        assert scheduled_bids.retune_tick({'apply_live': True}, retune).status_code == 202
        retune.assert_not_called()
        assert scheduled_bids.retune_tick({'apply_live': True}, retune).status_code == 200
        retune.assert_called_once_with({'apply_live': True}, scheduled_metrics=state.data['per_campaign'])
        assert state.data['per_campaign']['c1']['sales'] == 100
        assert scheduled_bids.core._dash_summary_cache == {}
        assert state.data['last_report_loaded_at'] == state.data['ts']


@pytest.mark.parametrize('failure,phase,category', [
    ('stale', 'poll', 'pending_timeout'),
    ('expired_url', 'download', 'report_unavailable'),
])
def test_bid_report_recovers_without_applying(failure, phase, category):
    from requests import HTTPError, Response
    from scripts.monitor_automation import summarize

    state = MemoryState()
    state.data = {'report_id': 'old', 'requested_at': 1}
    amazon = MagicMock()
    amazon.request_report.return_value = 'replacement'
    if failure == 'stale':
        amazon.get.return_value = {'status': 'PROCESSING'}
    else:
        amazon.get.return_value = {'status': 'COMPLETED', 'url': 'https://example.test/private'}
        expired = Response()
        expired.status_code = 403
        amazon.download_binary.side_effect = HTTPError('private signed URL', response=expired)
    retune = MagicMock()
    with patch.object(scheduled_bids, 'GCSState', return_value=state), patch.object(
        scheduled_bids.core, 'AmazonAdsClient', return_value=amazon
    ):
        assert scheduled_bids.retune_tick({'apply_live': True}, retune).status_code == 503
        assert 'report_id' not in state.data
        assert scheduled_bids.retune_tick({'apply_live': True}, retune).status_code == 202
    retune.assert_not_called()
    report = summarize({'profile': {'bid': state.data}})['profiles'][0]['bid']
    assert report['report_id'] == 'replacement'
    assert report['diagnostic']['phase'] == phase
    assert report['diagnostic']['category'] == category
    assert report['diagnostic']['retryable'] is True
    if failure == 'expired_url':
        assert report['diagnostic']['http_status'] == 403
    assert 'private' not in json.dumps(report)


def test_completed_empty_bid_report_does_not_call_retune():
    state = MemoryState()
    state.data = {'report_id': 'empty', 'requested_at': scheduled_bids.time.time()}
    amazon = MagicMock()
    amazon.get.return_value = {'status': 'COMPLETED', 'url': 'https://example.test/report'}
    amazon.download_binary.return_value = b'[]'
    retune = MagicMock()
    with patch.object(scheduled_bids, 'GCSState', return_value=state), patch.object(
        scheduled_bids.core, 'AmazonAdsClient', return_value=amazon
    ):
        response = scheduled_bids.retune_tick({'apply_live': True}, retune)
    assert response.status_code == 503
    assert state.data['last_result']['diagnostic']['category'] == 'no_campaign_metrics'
    assert 'report_id' not in state.data
    assert 'last_report_loaded_at' not in state.data
    retune.assert_not_called()


def test_monitor_shows_only_allowlisted_bid_hold_counts():
    from scripts.monitor_automation import summarize

    state = MemoryState()
    now = scheduled_bids.time.time()
    state.data = {'summary': {}, 'per_campaign': {'1': {}}, 'ts': now,
                  'last_report_loaded_at': now}
    retune = MagicMock(return_value=JSONResponse({
        'success': True, 'status': 'safety_hold',
        'ad_group_outcomes': {'outcomes': [
            {'status': 'blocked', 'reason': 'Product ad lacks verified ASIN economics: private-id'},
            {'status': 'blocked', 'reason': 'private vendor data'},
        ]},
        'keyword_dayparting': {'outcomes': [
            {'status': 'blocked', 'reason': 'insufficient_mature_conversion_data'},
            {'status': 'blocked', 'reason': 'insufficient_mature_conversion_data'},
        ]},
    }))
    with patch.object(scheduled_bids, 'GCSState', return_value=state), patch.object(
        scheduled_bids.core, '_dash_summary_cache', {}
    ):
        assert scheduled_bids.retune_tick({'apply_live': True}, retune).status_code == 200
    assert 'private' not in json.dumps(state.data)
    state.data['last_result']['hold_reasons']['private legacy data'] = 4
    bid = summarize({'profile': {'bid': state.data}})['profiles'][0]['bid']
    assert bid['last_report_loaded_at'] == now
    assert bid['hold_reasons'] == {
        'missing_verified_asin_economics': 1,
        'other_safety_hold': 1,
        'insufficient_mature_conversion_data': 2,
    }


@pytest.mark.parametrize('retryable,status,category', [
    (False, 500, 'retune_failed'),
    (True, 503, 'stale_metrics'),
])
def test_bid_apply_failure_records_sanitized_outcome(retryable, status, category):
    state = MemoryState()
    state.data = {'summary': {}, 'per_campaign': {'1': {}}, 'ts': scheduled_bids.time.time()}
    retune = MagicMock(return_value=JSONResponse({
        'error': True, 'message': 'private vendor response', 'retryable': retryable,
    }, status_code=status))
    with patch.object(scheduled_bids, 'GCSState', return_value=state), patch.object(
        scheduled_bids.core, '_dash_summary_cache', {}
    ):
        response = scheduled_bids.retune_tick({'apply_live': True}, retune)
    assert response.status_code == status
    result = state.data['last_result']
    assert result['diagnostic'] == {
        'phase': 'apply', 'category': category, 'retryable': retryable, 'http_status': status,
    }
    assert b'private' not in response.body
    assert 'message' not in result


def test_bid_tick_requests_fresh_report_at_exact_cache_cutoff():
    state = MemoryState()
    now = scheduled_bids.time.time()
    state.data = {'summary': {}, 'per_campaign': {'1': {}},
                  'ts': now - scheduled_bids.core._DASH_SUMMARY_TTL}
    amazon = MagicMock()
    amazon.request_report.return_value = 'replacement'
    retune = MagicMock()
    with patch.object(scheduled_bids, 'GCSState', return_value=state), patch.object(
        scheduled_bids.core, 'AmazonAdsClient', return_value=amazon
    ), patch.object(scheduled_bids.time, 'time', return_value=now):
        response = scheduled_bids.retune_tick({'apply_live': True}, retune)
    assert response.status_code == 202
    assert state.data['report_id'] == 'replacement'
    retune.assert_not_called()


@pytest.mark.parametrize('name', ['harvest', 'bids'])
def test_scheduler_preview_never_opens_storage(name):
    module = scheduled_harvest if name == 'harvest' else scheduled_bids
    function = module.harvest_tick if name == 'harvest' else module.retune_tick
    with patch.object(module, 'GCSState') as store:
        assert json.loads(function({'apply_live': True, 'dry_run': True}, MagicMock()).body)['dry_run']
        store.assert_not_called()


def test_failed_report_is_replaced_on_next_tick():
    state = MemoryState()
    state.data = {'pending': {'report_id': 'failed', 'day': '2026-10-01'}}
    amazon = MagicMock()
    amazon.get.return_value = {'status': 'FAILED'}
    amazon.request_report.return_value = 'replacement'
    with patch.object(scheduled_harvest, 'GCSState', return_value=state), patch.object(scheduled_harvest, 'AmazonAdsClient', return_value=amazon):
        assert scheduled_harvest.harvest_tick({'apply_live': True}, MagicMock()).status_code == 502
        assert 'pending' not in state.data
        assert scheduled_harvest.harvest_tick({'apply_live': True}, MagicMock()).status_code == 202
        assert state.data['pending']['report_id'] == 'replacement'


def test_disabled_and_inherited_keywords_not_updated():
    amazon = MagicMock()
    amazon.list_keywords.return_value = [
        {'keywordId': 'paused', 'adGroupId': 'a1', 'state': 'PAUSED', 'bid': 1.0},
        {'keywordId': 'inherited', 'adGroupId': 'a1', 'state': 'ENABLED'},
        {'keywordId': 'other_group', 'adGroupId': 'a2', 'state': 'ENABLED', 'bid': 1.0},
    ]
    state = MemoryState()
    with patch.object(keyword_dayparting, 'GCSState', return_value=state):
        result = retune_keywords(amazon, [{'adGroupId': 'a1', 'campaignId': 'c1'}], {},
            'PROTECT', True, _target_bid_from_baseline, _acos_protected_bid)
    assert result['updates_needed'] == 0
    amazon.put.assert_not_called()


def test_lock_rejects_overlap_and_releases_after_exception(monkeypatch):
    import sys
    import types
    from automation_store import GCSState, StateBusy
    class Conflict(Exception): pass
    class Missing(Exception): pass
    errors = types.ModuleType('google.api_core.exceptions')
    errors.PreconditionFailed, errors.NotFound = Conflict, Missing
    monkeypatch.setitem(sys.modules, 'google.api_core.exceptions', errors)
    store = GCSState.__new__(GCSState)
    store.lock = MagicMock()
    store.lock.generation = 7
    store.read = MagicMock(return_value={})
    with pytest.raises(RuntimeError):
        with store.locked():
            raise RuntimeError('simulated Amazon error')
    store.lock.delete.assert_called_once_with(if_generation_match=7)
    assert store.lock.upload_from_string.call_args.kwargs['if_generation_match'] == 0
    store.lock.reset_mock()
    store.lock.upload_from_string.side_effect = Conflict()
    with pytest.raises(StateBusy):
        with store.locked():
            pytest.fail('Concurrent writer acquired lock')
    store.lock.delete.assert_not_called()



def test_launch_campaign_is_created_paused():
    amazon = MagicMock()
    amazon.post.return_value = {
        'campaigns': {'success': [{'campaign': {'campaignId': 'c1'}}]}
    }
    campaign_id = launch_server._create_campaign(
        amazon, 'Example | AUTO DISCOVERY | 2026-10-01', 'AUTO', 10.0, '2026-10-01'
    )
    assert campaign_id == 'c1'
    payload = amazon.post.call_args.args[1]
    assert payload['campaigns'][0]['state'] == 'PAUSED'


def test_product_ad_rejection_fails_launch_closed():
    amazon = MagicMock()
    amazon.post.return_value = {
        'productAds': {'success': [], 'error': [{'index': 0, 'code': 'REJECTED'}]}
    }
    with pytest.raises(RuntimeError, match='Product ad creation was not acknowledged'):
        launch_server._create_product_ad(amazon, 'c1', 'a1', 'sku1', 'asin1')


def test_seed_negative_rejection_fails_launch_closed():
    amazon = MagicMock()
    amazon.create_negative_keywords.return_value = {
        'campaignNegativeKeywords': {
            'success': [],
            'error': [{'index': 0, 'code': 'REJECTED'}],
        }
    }
    with pytest.raises(RuntimeError, match='Seed negative creation was not fully acknowledged'):
        launch_server._apply_launch_seed_negatives(amazon, ['c1'])


def test_launch_bid_never_exceeds_protected_ceiling():
    discovery_bid, exact_bid = launch_server._protected_launch_bids(2.50)
    assert discovery_bid <= 2.50
    assert exact_bid == 2.50


def test_partial_launch_is_resumed_instead_of_blocked():
    amazon = MagicMock()
    existing = {
        'AUTO_DISCOVERY': {
            'campaignId': 'auto-1',
            'name': 'Example | AUTO DISCOVERY | 2026-10-01',
            'state': 'ENABLED',
        }
    }
    captured = {}

    def fake_launch(payload, authorization, token):
        captured.update(payload)
        return JSONResponse({'success': True, 'resumed_partial_launch': True})

    with (
        patch.object(extended_server, '_optional_dashboard_auth', return_value=None),
        patch.object(extended_server, '_product_from_key',
                     return_value=({'title': 'Example', 'sku': 'sku1', 'asin': 'asin1'}, {})),
        patch.object(extended_server, 'AmazonAdsClient', return_value=amazon),
        patch.object(extended_server, '_find_existing_launch_campaigns', return_value=existing),
        patch.object(extended_server.base, 'api_create_recommended_campaigns',
                     side_effect=fake_launch),
    ):
        response = extended_server.api_create_campaign_with_duplicate_protection(
            {'product_id': 'p1', 'apply_live': True}, 'Bearer test', 'test'
        )

    assert response.status_code == 200
    assert captured['_resume_campaigns'] == {'AUTO_DISCOVERY': 'auto-1'}


def test_paused_pair_is_resumed_not_treated_as_complete_duplicate():
    amazon = MagicMock()
    existing = {
        'AUTO_DISCOVERY': {'campaignId': 'auto-1', 'state': 'PAUSED'},
        'MANUAL_EXACT': {'campaignId': 'exact-1', 'state': 'PAUSED'},
    }
    captured = {}

    def fake_launch(payload, authorization, token):
        captured.update(payload)
        return JSONResponse({'success': True})

    with (
        patch.object(extended_server, '_optional_dashboard_auth', return_value=None),
        patch.object(extended_server, '_product_from_key',
                     return_value=({'title': 'Example', 'sku': 'sku1', 'asin': 'asin1'}, {})),
        patch.object(extended_server, 'AmazonAdsClient', return_value=amazon),
        patch.object(extended_server, '_find_existing_launch_campaigns', return_value=existing),
        patch.object(extended_server.base, 'api_create_recommended_campaigns',
                     side_effect=fake_launch),
    ):
        response = extended_server.api_create_campaign_with_duplicate_protection(
            {'product_id': 'p1', 'apply_live': True}, 'Bearer test', 'test'
        )

    assert response.status_code == 200
    assert captured['_resume_campaigns'] == {
        'AUTO_DISCOVERY': 'auto-1',
        'MANUAL_EXACT': 'exact-1',
    }


def test_extended_dashboard_uses_selected_launch_settings():
    patch_js = extended_server.DASHBOARD_PATCH_JS
    assert "byId('lDiscoveryPct')" in patch_js
    assert "byId('lMaxExact')" in patch_js
    assert 'discovery_budget_pct: 0.30' not in patch_js
    assert 'max_exact_keywords: 40' not in patch_js



def test_recovery_recreates_missing_product_ad():
    amazon = MagicMock()
    amazon.list_product_ads.return_value = []
    amazon.post.return_value = {
        'productAds': {'success': [{'productAd': {'adId': 'pa1'}}]}
    }
    created = launch_server._ensure_product_ad(
        amazon, 'c1', 'a1', 'sku1', 'asin1'
    )
    assert created is True
    amazon.post.assert_called_once()


def test_recovery_keeps_existing_product_ad_without_duplicate_write():
    amazon = MagicMock()
    amazon.list_product_ads.return_value = [{
        'adGroupId': 'a1',
        'sku': 'sku1',
        'asin': 'asin1',
        'state': 'ENABLED',
    }]
    created = launch_server._ensure_product_ad(
        amazon, 'c1', 'a1', 'sku1', 'asin1'
    )
    assert created is False
    amazon.post.assert_not_called()


def test_seed_negative_retry_skips_terms_already_present():
    amazon = MagicMock()
    seeded = launch_server._seed_negative_rows('c1')
    assert seeded
    amazon.list_campaign_negative_keywords.return_value = [
        {'keywordText': row['keywordText'], 'state': 'ENABLED'} for row in seeded
    ]
    result = launch_server._apply_launch_seed_negatives(amazon, ['c1'])
    assert result['negative_rows_created'] == 0
    amazon.create_negative_keywords.assert_not_called()


def test_product_ad_and_negative_list_helpers_use_campaign_filters():
    amazon = AmazonAdsClient.__new__(AmazonAdsClient)
    amazon.post = MagicMock(side_effect=[
        {'productAds': []},
        {'campaignNegativeKeywords': []},
    ])
    assert amazon.list_product_ads('c1') == []
    assert amazon.post.call_args_list[0].args[1]['campaignIdFilter'] == {'include': ['c1']}
    assert amazon.list_campaign_negative_keywords('c2') == []
    assert amazon.post.call_args_list[1].args[1]['campaignIdFilter'] == {'include': ['c2']}



def test_opportunity_profitability_gate_auto_launch():
    item = opportunity_monitor.classify_opportunity({
        'economics': {'economics_source': 'product_margin', 'gross_margin': .4, 'profitable_acos': .3},
        'product_id': 'p1',
        'product_title': 'Liquid Kelp',
        'target_type': 'KEYWORD',
        'target': 'liquid kelp fertilizer',
        'clicks': 10,
        'orders': 3,
        'sales': 90.0,
        'spend': 20.0,
        'acos': 20.0 / 90.0,
        'conversion_rate': 0.30,
    })
    assert item['decision'] == 'AUTO_LAUNCH'


def test_opportunity_profitability_gate_queues_weaker_winner():
    item = opportunity_monitor.classify_opportunity({
        'product_id': 'p1',
        'product_title': 'Liquid Kelp',
        'target_type': 'KEYWORD',
        'target': 'seaweed plant food',
        'clicks': 6,
        'orders': 1,
        'sales': 29.99,
        'spend': 12.0,
        'acos': 12.0 / 29.99,
        'conversion_rate': 1 / 6,
    })
    assert item['decision'] == 'APPROVAL'


def test_opportunity_profitability_gate_ignores_unprofitable_term():
    item = opportunity_monitor.classify_opportunity({
        'product_id': 'p1',
        'product_title': 'Liquid Kelp',
        'target_type': 'KEYWORD',
        'target': 'fertilizer',
        'clicks': 20,
        'orders': 1,
        'sales': 20.0,
        'spend': 30.0,
        'acos': 1.5,
        'conversion_rate': 0.05,
    })
    assert item['decision'] == 'IGNORE'


def test_opportunity_aggregates_related_asin_from_discovery_rows():
    rows = [
        {'campaignId': 'c1', 'searchTerm': 'B012345678', 'clicks': 5, 'purchases7d': 1, 'cost': 8, 'sales7d': 30},
        {'campaignId': 'c1', 'searchTerm': 'B012345678', 'clicks': 5, 'purchases7d': 2, 'cost': 10, 'sales7d': 60},
    ]
    discovery = {'c1': {
        'product_id': 'p1',
        'title': 'Dog Urine Neutralizer',
        'sku': 'sku1',
        'asin': 'B0NATURE01',
        'suggested_bid': 0.75,
    }}
    result = opportunity_monitor.aggregate_opportunities(rows, discovery)
    assert len(result) == 1
    assert result[0]['target_type'] == 'ASIN'
    assert result[0]['orders'] == 3
    assert result[0]['sales'] == 90
    assert result[0]['conversion_rate'] == 0.30


def test_process_opportunities_auto_launches_only_strong_and_queues_weaker(monkeypatch):
    strong = {
        'economics': {'economics_source': 'product_margin', 'gross_margin': .4, 'profitable_acos': .3},
        'product_id': 'p1', 'product_title': 'Liquid Kelp', 'sku': 'sku1', 'asin': 'a1',
        'suggested_bid': .75, 'source_campaign_id': 'c1', 'target': 'liquid kelp fertilizer',
        'target_type': 'KEYWORD', 'clicks': 10, 'orders': 3, 'spend': 20, 'sales': 90,
        'conversion_rate': .30, 'acos': .2222, 'key': 'p1:keyword:strong',
    }
    weak = {
        'product_id': 'p1', 'product_title': 'Liquid Kelp', 'sku': 'sku1', 'asin': 'a1',
        'suggested_bid': .75, 'source_campaign_id': 'c1', 'target': 'seaweed plant food',
        'target_type': 'KEYWORD', 'clicks': 6, 'orders': 1, 'spend': 10, 'sales': 25,
        'conversion_rate': .1667, 'acos': .4, 'key': 'p1:keyword:weak',
    }
    monkeypatch.setattr(opportunity_monitor, 'build_discovery_map', lambda client: {'c1': {}})
    monkeypatch.setattr(opportunity_monitor, 'aggregate_opportunities', lambda rows, discovery: [strong, weak])
    launch = MagicMock(return_value={'success': True, 'campaign_id': 'new1'})
    monkeypatch.setattr(opportunity_monitor, 'launch_opportunity', launch)
    state = {}
    result = opportunity_monitor.process_opportunities([], MagicMock(), state, live=True)
    assert len(result['auto_launches']) == 1
    assert len(result['approval_queue']) == 1
    assert 'p1:keyword:strong' in state['launched']
    assert 'p1:keyword:weak' in state['approvals']


def test_rejected_opportunity_does_not_reappear(monkeypatch):
    item = {
        'product_id': 'p1', 'product_title': 'Liquid Kelp', 'sku': 'sku1', 'asin': 'a1',
        'suggested_bid': .75, 'source_campaign_id': 'c1', 'target': 'seaweed plant food',
        'target_type': 'KEYWORD', 'clicks': 6, 'orders': 1, 'spend': 10, 'sales': 25,
        'conversion_rate': .1667, 'acos': .4, 'key': 'p1:keyword:weak',
    }
    monkeypatch.setattr(opportunity_monitor, 'build_discovery_map', lambda client: {'c1': {}})
    monkeypatch.setattr(opportunity_monitor, 'aggregate_opportunities', lambda rows, discovery: [item])
    state = {'rejected': {'p1:keyword:weak': {'rejected_at': 1}}}
    result = opportunity_monitor.process_opportunities([], MagicMock(), state, live=True)
    assert result['approval_queue'] == []


def test_opportunity_launch_recovers_paused_campaign_and_missing_target():
    amazon = MagicMock()
    amazon.list_campaigns.return_value = [{
        'campaignId': 'c1',
        'name': opportunity_monitor._campaign_name('Liquid Kelp', 'p1', 'ASIN', 'B012345678'),
        'state': 'PAUSED',
    }]
    amazon.list_ad_groups.return_value = [{'adGroupId': 'g1'}]
    amazon.list_product_ads.return_value = [{'adGroupId': 'g1', 'sku': 'sku1', 'state': 'ENABLED'}]
    amazon.list_targets.return_value = []
    amazon.create_targets.return_value = {
        'targetingClauses': {'success': [{'targetingClause': {'targetId': 't1'}}]}
    }
    amazon.put.return_value = {'campaigns': {'success': [{'campaign': {'campaignId': 'c1'}}]}}
    item = {
        'product_id': 'p1',
        'product_title': 'Liquid Kelp',
        'sku': 'sku1',
        'asin': 'B0NATURE01',
        'suggested_bid': .75,
        'target_type': 'ASIN',
        'target': 'B012345678',
    }
    with patch.object(opportunity_monitor, 'choose_budget_protected_bid', return_value=(.4, .8, .6)), \
            patch.object(opportunity_monitor, '_preflight_test', return_value=(5., .6)):
        result = opportunity_monitor.launch_opportunity(amazon, item)
    assert result['success'] is True
    amazon.create_targets.assert_called_once()
    amazon.put.assert_called_once()


def test_opportunity_tick_preview_never_opens_storage():
    with patch.object(opportunity_monitor, 'GCSState') as store:
        response = opportunity_monitor.opportunity_tick({'apply_live': False})
    assert response.status_code == 200
    assert json.loads(response.body)['dry_run'] is True
    store.assert_not_called()


def test_scheduler_configuration_includes_opportunity_job():
    from pathlib import Path
    text = Path('setup-scheduler.sh').read_text()
    assert 'ppc-opportunity-tick' in text
    assert 'route=opportunity-tick' in text



def test_existing_harvest_scheduler_also_drives_opportunity_monitor():
    harvest_response = JSONResponse({'success': True, 'status': 'requested'}, status_code=202)
    opportunity_response = JSONResponse({'success': True, 'status': 'requested'}, status_code=202)
    growth_response = JSONResponse({'success': True, 'status': 'waiting_for_fresh_metrics'}, status_code=202)
    with (
        patch.object(final_server, 'verify_internal_token'),
        patch('scheduled_harvest.harvest_tick', return_value=harvest_response) as harvest,
        patch.object(final_server.opportunity_monitor, 'opportunity_tick', return_value=opportunity_response) as opportunity,
        patch.object(final_server.sales_growth_engine, 'growth_tick', return_value=growth_response) as growth,
    ):
        response = final_server.api_automation_harvest_tick(
            {'apply_live': True}, 'Bearer test', 'test'
        )
    assert response.status_code == 202
    harvest.assert_called_once()
    opportunity.assert_called_once_with({'apply_live': True})
    growth.assert_called_once_with({'apply_live': True})


def test_harvest_scheduler_surfaces_growth_failure():
    ok = JSONResponse({'success': True, 'status': 'already_completed'})
    failed = JSONResponse({'success': False, 'message': 'growth failed'}, status_code=503)
    with (
        patch.object(final_server, 'verify_internal_token'),
        patch('scheduled_harvest.harvest_tick', return_value=ok),
        patch.object(final_server.opportunity_monitor, 'opportunity_tick', return_value=ok),
        patch.object(final_server.sales_growth_engine, 'growth_tick', return_value=failed),
    ):
        response = final_server.api_automation_harvest_tick(
            {'apply_live': True}, 'Bearer test', 'test'
        )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body['success'] is False
    assert body['failures'][0]['workflow'] == 'growth'



def test_non_b0_asin_is_classified_as_asin():
    rows = [{
        'campaignId': 'c1',
        'searchTerm': '123456789X',
        'clicks': 5,
        'purchases7d': 1,
        'cost': 5,
        'sales7d': 30,
    }]
    discovery = {'c1': {
        'product_id': 'p1', 'title': 'Example', 'sku': 'sku1',
        'asin': 'B0NATURE01', 'suggested_bid': .75,
    }}
    result = opportunity_monitor.aggregate_opportunities(rows, discovery)
    assert result[0]['target_type'] == 'ASIN'


def test_ten_letter_keyword_is_not_misclassified_as_asin():
    rows = [{
        'campaignId': 'c1',
        'searchTerm': 'fertilizer',
        'clicks': 5,
        'purchases7d': 1,
        'cost': 5,
        'sales7d': 30,
    }]
    discovery = {'c1': {
        'product_id': 'p1', 'title': 'Example', 'sku': 'sku1',
        'asin': 'B0NATURE01', 'suggested_bid': .75,
    }}
    result = opportunity_monitor.aggregate_opportunities(rows, discovery)
    assert result[0]['target_type'] == 'KEYWORD'


def test_enabled_discovery_campaign_wins_over_older_paused_campaign(monkeypatch):
    amazon = MagicMock()
    amazon.list_campaigns.return_value = [
        {'campaignId': 'old', 'name': 'Example | AUTO DISCOVERY | 2026-09-01', 'state': 'PAUSED'},
        {'campaignId': 'new', 'name': 'Example | AUTO DISCOVERY | 2026-10-01', 'state': 'ENABLED'},
    ]
    monkeypatch.setattr(opportunity_monitor, 'load_products', lambda: [{'Title': 'Example', 'SKU': 'sku1'}])
    result = opportunity_monitor.build_discovery_map(amazon)
    assert 'new' in result
    assert 'old' not in result
    amazon.list_campaigns.assert_called_once()


def test_opportunity_campaign_identity_uses_product_and_target_hash():
    a = opportunity_monitor._campaign_name(
        'Very Long Shared Product Title ' * 4, 'product-A', 'KEYWORD',
        'long target phrase with shared prefix alpha'
    )
    b = opportunity_monitor._campaign_name(
        'Very Long Shared Product Title ' * 4, 'product-B', 'KEYWORD',
        'long target phrase with shared prefix beta'
    )
    assert a != b
    assert len(a) <= 128 and len(b) <= 128


def test_auto_launch_daily_cap_persists_across_invocations(monkeypatch):
    base = {
        'economics': {'economics_source': 'product_margin', 'gross_margin': .4, 'profitable_acos': .3},
        'product_id': 'p1', 'product_title': 'Example', 'sku': 'sku1', 'asin': 'B0NATURE01',
        'suggested_bid': .75, 'source_campaign_id': 'c1', 'target_type': 'KEYWORD',
        'clicks': 10, 'orders': 3, 'spend': 10, 'sales': 90,
        'conversion_rate': .3, 'acos': .1111,
    }
    first = [{**base, 'target': f'winner {i}', 'key': f'k{i}'} for i in range(3)]
    fourth = [{**base, 'target': 'winner 4', 'key': 'k4'}]
    monkeypatch.setattr(opportunity_monitor, 'build_discovery_map', lambda client: {'c1': {}})
    batches = iter([first, fourth])
    monkeypatch.setattr(opportunity_monitor, 'aggregate_opportunities', lambda rows, discovery: next(batches))
    monkeypatch.setattr(opportunity_monitor, 'launch_opportunity',
                        lambda client, item: {'success': True, 'campaign_id': item['key']})
    monkeypatch.setattr(opportunity_monitor, 'eastern_day', lambda: date(2026, 10, 2))
    state = {}
    saved = []
    persist = lambda current: saved.append(copy.deepcopy(current))
    one = opportunity_monitor.process_opportunities([], MagicMock(), state, True, persist)
    two = opportunity_monitor.process_opportunities([], MagicMock(), state, True, persist)
    assert one['auto_launches_today'] == 3
    assert two['auto_launches_today'] == 3
    assert state['approvals']['k4']['reason'] == 'daily_auto_launch_limit'
    assert state['auto_launch_counts']['2026-10-02'] == 3


def test_auto_launch_slot_is_persisted_before_launch(monkeypatch):
    item = {
        'economics': {'economics_source': 'product_margin', 'gross_margin': .4, 'profitable_acos': .3},
        'product_id': 'p1', 'product_title': 'Example', 'sku': 'sku1', 'asin': 'B0NATURE01',
        'suggested_bid': .75, 'source_campaign_id': 'c1', 'target': 'winner',
        'target_type': 'KEYWORD', 'clicks': 10, 'orders': 3, 'spend': 10, 'sales': 90,
        'conversion_rate': .3, 'acos': .1111, 'key': 'k1',
    }
    monkeypatch.setattr(opportunity_monitor, 'build_discovery_map', lambda client: {'c1': {}})
    monkeypatch.setattr(opportunity_monitor, 'aggregate_opportunities', lambda rows, discovery: [item])
    monkeypatch.setattr(opportunity_monitor, 'eastern_day', lambda: date(2026, 10, 2))
    events = []
    def persist(current):
        events.append(('persist', current['auto_launch_counts']['2026-10-02']))
    def launch(client, opportunity):
        events.append(('launch', opportunity['key']))
        return {'success': True, 'campaign_id': 'cnew'}
    monkeypatch.setattr(opportunity_monitor, 'launch_opportunity', launch)
    opportunity_monitor.process_opportunities([], MagicMock(), {}, True, persist)
    assert events[0] == ('persist', 1)
    assert events[1] == ('launch', 'k1')


def test_keyword_opportunity_dedupes_existing_manual_exact():
    amazon = MagicMock()
    amazon.list_campaigns.side_effect = [
        [],
        [{'campaignId': 'exact1', 'name': 'Example | MANUAL EXACT | 2026-10-01', 'state': 'ENABLED'}],
    ]
    amazon.list_keywords.return_value = [{
        'keywordText': 'liquid kelp fertilizer',
        'matchType': 'EXACT',
        'state': 'ENABLED',
    }]
    item = {
        'product_id': 'p1', 'product_title': 'Example', 'sku': 'sku1', 'asin': 'B0NATURE01',
        'suggested_bid': .75, 'target_type': 'KEYWORD', 'target': 'liquid kelp fertilizer',
    }
    with patch.object(opportunity_monitor, 'choose_budget_protected_bid', return_value=(.4, .8, .6)):
        result = opportunity_monitor.launch_opportunity(amazon, item)
    assert result['duplicate_prevented'] is True
    assert result['reason'] == 'already_in_manual_exact'
    amazon.post.assert_not_called()


@pytest.mark.parametrize('value', ['Infinity', float('nan'), 1.99, 25.01, 'bad'])
def test_opportunity_daily_budget_rejects_unsafe_values(value):
    with pytest.raises(ValueError):
        opportunity_monitor._validated_daily_budget(value)


def test_approve_opportunity_returns_422_before_storage_for_bad_budget():
    with patch.object(opportunity_monitor, 'GCSState') as store:
        response = opportunity_monitor.approve_opportunity(
            'k1', {'apply_live': True, 'daily_budget': 'Infinity'}
        )
    assert response.status_code == 422
    store.assert_not_called()


def test_opportunity_queue_uses_native_accessible_dialog():
    js = extended_server.DASHBOARD_PATCH_JS
    assert "createElement('dialog')" in js
    assert "showModal()" in js
    assert "opportunityQueueTitle" in js
    assert "addEventListener('cancel'" in js
    assert "opportunityReturnFocus" in js
