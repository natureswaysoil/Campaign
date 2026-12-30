"""Night bid recovery, shared-lock behaviour and opportunity report recovery."""
import copy
import json
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.responses import JSONResponse
from requests import HTTPError

import automation_store
import budget_dayparting
import final_server
import keyword_dayparting
import launch_preflight
import legacy_bid_recovery
import opportunity_monitor as opportunity
import profit_guard as guards
import server_with_bids as bids
from automation_store import StateBusy, wait_locked
from profit_intelligence import ET, Policy

ASIN = 'B012345678'
GOOD = {'c': {'spend': 100, 'sales': 1000}}


@pytest.fixture
def db(monkeypatch):
    data, locks = {}, set()

    class Store:
        def __init__(self, name): self.name = name
        def read(self): return copy.deepcopy(data.get(self.name, {}))
        def save(self, value): data[self.name] = json.loads(json.dumps(value))

        @contextmanager
        def locked(self):
            if self.name in locks:
                raise StateBusy('busy')
            locks.add(self.name)
            try:
                yield self.read()
            finally:
                locks.discard(self.name)

    monkeypatch.setenv('AUTOMATION_STATE_BUCKET', 'test')
    monkeypatch.setattr(guards, 'LOCK_WAIT_SECONDS', 0)
    for module in (automation_store, bids, keyword_dayparting, guards, opportunity,
                   launch_preflight, legacy_bid_recovery):
        monkeypatch.setattr(module, 'GCSState', Store)
    monkeypatch.setattr('optimize_campaigns.load_products', lambda: [])
    now = time.time()
    data['profit-data'] = {'complete_spend_at': now, 'metrics': [], 'products': {ASIN: {
        'asin': ASIN, 'sku': 'soil', 'price': 40., 'cogs': 5., 'fees': 6., 'shipping': 3., 'updated_at': now,
        'inventory': 1000, 'inventory_at': now, 'daily_units': 2., 'velocity_at': now}}}
    set_policy(data)
    return SimpleNamespace(data=data, locks=locks, now=now)


def set_policy(data, **values):
    defaults = {'target_acos': .35, 'profit_reserve': .05, 'exploration_cvr': .03}
    defaults.update(values)
    data['profit-policy'] = {'policy': Policy(daily_limit=100, **defaults).model_dump()}


def add_metric(db, clicks, orders, **extra):
    day = (datetime.fromtimestamp(db.now, ET).date() - timedelta(days=20)).isoformat()
    db.data['profit-data']['metrics'].append({
        'grain': 'campaign', 'date': day, 'campaign_id': 'c', 'clicks': clicks, 'orders': orders,
        'sales': orders * 40., 'spend': clicks * .4, 'impressions': 1000, 'observed_at': db.now, **extra})


class Amazon:
    """Stateful account. Every write passes the real guard."""
    def __init__(self, group_bid=.4, keyword_bid=.4, empty=False):
        self.profit_product_asin = None
        self.sent, self.fail = [], False
        self.rows = {'campaigns': [], 'adGroups': [], 'keywords': [], 'productAds': [], 'targetingClauses': [],
                     'campaignNegativeKeywords': []}
        if not empty:
            self.rows['campaigns'] = [{'campaignId': 'c', 'name': 'P', 'state': 'ENABLED',
                                       'budget': {'budget': 20., 'budgetType': 'DAILY'}}]
            self.rows['adGroups'] = [{'campaignId': 'c', 'adGroupId': 'g', 'state': 'ENABLED', 'defaultBid': group_bid}]
            self.rows['keywords'] = [{'campaignId': 'c', 'adGroupId': 'g', 'keywordId': 'k', 'state': 'ENABLED', 'bid': keyword_bid}]
            self.rows['productAds'] = [{'campaignId': 'c', 'adGroupId': 'g', 'adId': 'a', 'asin': ASIN, 'sku': 'soil', 'state': 'ENABLED'}]

    def of(self, key, cid): return [dict(r) for r in self.rows[key] if cid in (None, r['campaignId'])]
    def list_campaigns(self): return self.of('campaigns', None)
    def list_ad_groups(self, cid=None): return self.of('adGroups', cid)
    def list_keywords(self, cid): return self.of('keywords', cid)
    def list_targets(self, cid): return self.of('targetingClauses', cid)
    def list_product_ads(self, cid): return self.of('productAds', cid)
    def list_all(self, _path, key, _filters=None): return self.of(key, None)
    def get_ad_group_bid_recommendation(self, *_): return {'low': .3, 'suggested': .4, 'high': .5}

    def write(self, method, endpoint, body):
        def send(prepared):
            if self.fail:
                raise TimeoutError('no answer')
            key, id_key = guards.ENDPOINTS[endpoint]
            self.sent.append((method, endpoint, copy.deepcopy(prepared[key])))
            done = []
            for row in prepared[key]:
                if method == 'POST':
                    row = {**row, id_key: f'{key}-{len(self.rows[key]) + 1}'}
                    self.rows[key].append(row)
                else:
                    next(r for r in self.rows[key] if r[id_key] == row[id_key]).update(row)
                done.append({id_key: row[id_key]})
            return {key: {'success': done}}
        return guards.guarded_write(self, method, endpoint, body, send)

    def put(self, endpoint, body, **_): return self.write('PUT', endpoint, body)
    def post(self, endpoint, body, **_): return self.write('POST', endpoint, body)
    def create_keywords(self, rows): return self.post('/sp/keywords', {'keywords': rows})
    def create_targets(self, rows): return self.post('/sp/targets', {'targetingClauses': rows})
    @property
    def bids(self): return self.rows['adGroups'][0]['defaultBid'], self.rows['keywords'][0]['bid']


def tick(amazon, mode, metrics):
    with patch.object(bids, 'AmazonAdsClient', return_value=amazon), \
            patch.object(bids, 'get_budget_protection_mode', return_value=mode):
        return json.loads(bids.retune_existing_bids({'apply_live': True}, scheduled_metrics=metrics).body)


def night(amazon, metrics):
    tick(amazon, 'TAPER', metrics)
    tick(amazon, 'PROTECT', metrics)
    assert max(amazon.bids) < .2


# ---- 1. night cuts -------------------------------------------------------

@pytest.mark.parametrize('metrics', [
    {'c': {'spend': 1, 'sales': 0}},            # new campaign, below the $20 threshold
    {'c': {'spend': 10, 'sales': 20}},          # above the ACOS ceiling
    {'other': {'spend': 1, 'sales': 1}},        # campaign missing from the report
])
@pytest.mark.parametrize('evidence', [True, False])
def test_night_cut_recovers_to_previous_bid_and_no_higher(db, metrics, evidence):
    if evidence:
        add_metric(db, 400, 60)
        add_metric(db, 200, 30, grain='keyword', keyword_id='k')
    amazon = Amazon()
    for _ in range(3):
        night(amazon, metrics)
        tick(amazon, 'PRIME', metrics)
        assert amazon.bids == (.4, .4)
        tick(amazon, 'PRIME', metrics)
        assert amazon.bids == (.4, .4)


def test_low_click_keyword_recovers_in_profitable_campaign(db):
    add_metric(db, 400, 60)
    add_metric(db, 12, 3, grain='keyword', keyword_id='k')
    amazon = Amazon()
    night(amazon, GOOD)
    tick(amazon, 'PRIME', GOOD)
    assert amazon.bids[1] <= .42


def test_circuit_breaker_still_lowers_daytime_bid(db):
    amazon = Amazon()
    bad = {'c': {'spend': 50, 'sales': 0}}
    night(amazon, bad)
    tick(amazon, 'PRIME', bad)
    assert max(amazon.bids) <= .15


def test_other_change_after_night_cut_is_not_undone(db):
    amazon = Amazon()
    metrics = {'c': {'spend': 1, 'sales': 0}}
    night(amazon, metrics)
    amazon.rows['adGroups'][0]['defaultBid'] = amazon.rows['keywords'][0]['bid'] = .11
    tick(amazon, 'PRIME', metrics)
    assert amazon.bids == (.11, .11)


@pytest.mark.parametrize('change', [
    lambda d: d['products'][ASIN].update(inventory=0),
    lambda d: d['products'][ASIN].update(cogs=30.),
    lambda d: d.update(complete_spend_at=time.time() - 7200),
])
def test_safety_blocks_still_apply_to_recovery(db, change):
    amazon = Amazon()
    metrics = {'c': {'spend': 1, 'sales': 0}}
    night(amazon, metrics)
    before = amazon.bids
    change(db.data['profit-data'])
    tick(amazon, 'PRIME', metrics)
    assert amazon.bids == before


def test_recovery_resumes_after_stale_feed_and_ambiguous_write(db):
    amazon = Amazon()
    metrics = {'c': {'spend': 1, 'sales': 0}}
    tick(amazon, 'TAPER', metrics)
    amazon.fail = True
    tick(amazon, 'PROTECT', metrics)  # Amazon never applied this second cut.
    amazon.fail = False
    db.data['profit-data']['complete_spend_at'] = time.time() - 7200
    tick(amazon, 'PRIME', metrics)
    assert max(amazon.bids) < .2
    db.data['profit-data']['complete_spend_at'] = time.time()
    tick(amazon, 'PRIME', metrics)
    assert amazon.bids == (.4, .4)


def test_non_daypart_writes_cannot_use_recovery(db):
    amazon = Amazon()
    night(amazon, GOOD)
    # Exploration is on by default, so a non-daypart raise up to the ceiling is allowed.
    amazon.put('/sp/keywords', {'keywords': [{'keywordId': 'k', 'bid': .4}]})
    assert amazon.rows['keywords'][0]['bid'] <= .42


# ---- 2. keywords created at night ----------------------------------------

def test_keyword_harvested_at_night_gets_normal_daytime_bid(db):
    add_metric(db, 400, 100)
    amazon = Amazon()
    product = {'Product_ID': 'p', 'Title': 'Example', 'SKU': 'soil', 'ASIN': ASIN, 'Suggested_Bid': '.75'}
    pair = {'AUTO_DISCOVERY': {'campaignId': 'd'}, 'MANUAL_EXACT': {'campaignId': 'c'}}
    ext = final_server.extended_server
    with patch.object(final_server, 'load_products', return_value=[product]), \
            patch.object(ext, '_find_existing_launch_campaigns', return_value=pair), \
            patch.object(ext, '_first_ad_group_id', return_value='g'), \
            patch.object(ext, 'classify_search_terms', return_value={'winners': [{'term': 'soil booster', 'sales': 100, 'acos': .1}]}), \
            patch.object(budget_dayparting, 'get_budget_protection_mode', return_value='PROTECT'):
        response = final_server.harvest_report_rows({'apply_live': True}, amazon, [], 'r', 's', 'e')
    assert response.status_code == 200
    created = amazon.rows['keywords'][-1]
    assert created['bid'] == .26
    preview = keyword_dayparting.retune_keywords(
        amazon, amazon.rows['adGroups'], GOOD, 'PRIME', True, bids._target_bid_from_baseline,
        bids._acos_protected_bid, restore_records=db.data['profit-write-guard']['daypart_restore'])['preview'][-1]
    assert (preview['baselineBid'], preview['newBid']) == (.75, .86)
    assert db.data['keyword-baselines']['baselines'][created['keywordId']] == .75


# ---- 3. opportunity launches ---------------------------------------------

ITEM = {'product_id': 'p1', 'product_title': 'Kelp', 'sku': 'soil', 'asin': ASIN, 'suggested_bid': .5,
        'target_type': 'KEYWORD', 'target': 'kelp food', 'key': 'p1:keyword:kelp-food', 'decision': 'AUTO_LAUNCH',
        'orders': 5, 'sales': 200, 'acos': .1}


@pytest.mark.parametrize('policy', [
    {'exploration_cvr': .03}, {'product_exploration': {ASIN: {'cvr': .03, 'daily_budget': 5}}}])
def test_test_budget_shrinks_to_saved_limit_and_launches(db, policy):
    set_policy(db.data, **policy)
    amazon = Amazon(empty=True)
    result = opportunity.launch_opportunity(amazon, ITEM)
    assert (result['daily_budget'], result['requested_daily_budget']) == (5, 7)
    assert amazon.rows['campaigns'][0]['state'] == 'ENABLED'
    assert amazon.rows['campaigns'][0]['budget']['budget'] == 5


def test_leftover_seven_dollar_campaign_is_reduced_then_enabled(db):
    set_policy(db.data, exploration_cvr=.03)
    amazon = Amazon(empty=True)
    amazon.rows['campaigns'] = [{'campaignId': 'c', 'state': 'PAUSED', 'budget': {'budget': 7., 'budgetType': 'DAILY'},
                                 'name': opportunity._campaign_name('Kelp', 'p1', 'KEYWORD', 'kelp food')}]
    opportunity.launch_opportunity(amazon, ITEM)
    assert len(amazon.rows['campaigns']) == 1
    assert amazon.rows['campaigns'][0]['state'] == 'ENABLED'
    assert amazon.rows['campaigns'][0]['budget']['budget'] == 5


def test_launch_the_guard_refuses_creates_nothing(db):
    amazon = Amazon(empty=True)
    db.data['profit-data']['products'][ASIN]['inventory'] = 0
    with pytest.raises(guards.GuardBlocked):
        opportunity.launch_opportunity(amazon, ITEM)
    assert amazon.sent == []


def report_client(**extra):
    client = MagicMock()
    client.get.return_value = {'status': 'COMPLETED', 'url': 'https://report'}
    client.download_binary.return_value = b'[]'
    client.request_report.return_value = 'new'
    for key, value in extra.items():
        setattr(client, key, value)
    return client


def opportunity_tick(client, error):
    with patch.object(opportunity, 'AmazonAdsClient', return_value=client), \
            patch.object(opportunity, 'build_discovery_map', return_value={}), \
            patch.object(opportunity, 'aggregate_opportunities', return_value=[dict(ITEM)]), \
            patch.object(opportunity, 'classify_opportunity', side_effect=lambda x: x), \
            patch.object(opportunity, 'launch_opportunity', side_effect=error):
        return opportunity.opportunity_tick({'apply_live': True})


@pytest.mark.parametrize('error,early', [(guards.GuardBlocked('hold'), 202), (RuntimeError('down'), 502)])
def test_unlaunchable_item_retries_then_releases_the_report(db, error, early):
    today = opportunity.eastern_day().isoformat()
    pending = {'report_id': 'r', 'day': today, 'requested_at': time.time()}
    db.data['opportunity-workflow'] = {'pending': pending}
    assert opportunity_tick(report_client(), error).status_code == early
    state = db.data['opportunity-workflow']
    assert state['pending']['report_id'] == 'r' and 'completed_day' not in state
    state['pending']['first_applied_at'] -= opportunity.LAUNCH_RETRY_SECONDS
    opportunity_tick(report_client(), error)
    state = db.data['opportunity-workflow']
    assert 'pending' not in state and state['completed_day'] == today
    assert ITEM['key'] in state['approvals']


def test_old_failure_does_not_fail_later_runs():
    state = {'approvals': {'old': {'reason': 'auto_launch_failed'}}}
    with patch.object(opportunity, 'build_discovery_map', return_value={}):
        assert opportunity.process_opportunities([], MagicMock(), state, True)['success'] is True


def test_jammed_old_report_is_replaced(db):
    db.data['opportunity-workflow'] = {'pending': {'report_id': 'old', 'day': '2026-01-01', 'requested_at': 1}}
    assert opportunity_tick(report_client(), None).status_code == 202
    assert db.data['opportunity-workflow']['pending']['report_id'] == 'new'


def test_expired_download_is_discarded(db):
    db.data['opportunity-workflow'] = {'pending': {'report_id': 'r', 'day': 'd', 'requested_at': time.time()}}
    error = HTTPError(response=SimpleNamespace(status_code=403))
    client = report_client(download_binary=MagicMock(side_effect=error))
    assert opportunity_tick(client, None).status_code == 503
    assert 'pending' not in db.data['opportunity-workflow']


# ---- 4. shared lock ------------------------------------------------------

def test_busy_lock_is_not_reported_as_unconfirmed(db):
    db.locks.add('profit-write-guard')
    amazon = Amazon()
    rows = [{'keywordId': 'k', 'bid': .1}, {'keywordId': 'k', 'bid': .09}]
    result = guards.apply_isolated_bids(amazon, '/sp/keywords', rows)
    assert (result['status'], result['busy'], result['unconfirmed'], result['success']) == ('lock_busy', 2, 0, False)
    assert amazon.sent == []


def test_wait_locked_waits_then_releases_and_times_out():
    held = {'left': 2, 'released': 0}

    class Store:
        @contextmanager
        def locked(self):
            if held['left']:
                held['left'] -= 1
                raise StateBusy('busy')
            try:
                yield {'ok': True}
            finally:
                held['released'] += 1

    with wait_locked(Store(), 5, poll=0) as state:
        assert state == {'ok': True}
    with pytest.raises(ValueError):
        with wait_locked(Store(), 5, poll=0):
            raise ValueError
    assert held['released'] == 2
    held['left'] = 99
    with pytest.raises(StateBusy):
        with wait_locked(Store(), 0):
            pass


def test_jobs_start_at_different_minutes():
    text = (Path(__file__).parent / 'setup-scheduler.sh').read_text()
    minutes = [line.split("'")[1].split()[0] for line in text.splitlines() if line.strip().startswith('schedule=')]
    assert len(minutes) == len(set(minutes)) == 4
    assert '--schedule="$schedule"' in text


def test_monitor_alerts_on_stuck_lock_only():
    from scripts.monitor_automation import summarize
    now = time.time()
    alerts = summarize({'p': {'locks': {'profit-write-guard': now - 7200, 'bid-workflow': now - 60}}}, now)['alerts']
    assert [a for a in alerts if 'lock' in a] == ['profit-write-guard lock held 2.0 hours; see lock recovery in AUTOMATION_V2.md']


# ---- 5. harvest errors ---------------------------------------------------

def test_harvest_failure_keeps_its_message(monkeypatch):
    monkeypatch.setenv('DAILY_OPTIMIZER_TOKEN', 't')
    ok = JSONResponse({'success': True})
    with patch('scheduled_harvest.harvest_tick', return_value=JSONResponse({'message': 'real reason'}, status_code=503)), \
            patch.object(opportunity, 'opportunity_tick', return_value=ok), \
            patch.object(final_server.sales_growth_engine, 'growth_tick', return_value=ok):
        response = final_server.api_automation_harvest_tick({'apply_live': True}, None, 't')
    assert json.loads(response.body)['failures'][0]['result']['message'] == 'real reason'


# ---- bids stuck before recovery records existed --------------------------

PRODUCT = {'Product_ID': 'p1', 'Title': 'Kelp', 'SKU': 'soil', 'ASIN': ASIN, 'Suggested_Bid': '.75'}
NEW = {'c': {'spend': 1, 'sales': 0}}


def legacy_tick(amazon, mode='PRIME', metrics=NEW, products=(PRODUCT,)):
    with patch('optimize_campaigns.load_products', return_value=list(products)):
        return tick(amazon, mode, metrics)


@pytest.mark.parametrize('first_mode', ['PRIME', 'TAPER', 'PROTECT'])
def test_stuck_bids_recover_to_saved_baseline(db, first_mode):
    db.data['keyword-baselines'] = {'baselines': {'k': .4}}
    db.data['ad-group-baselines'] = {'baselines': {'g': .4}}
    amazon = Amazon(.14, .14)
    legacy_tick(amazon, first_mode)
    legacy_tick(amazon)
    assert amazon.bids == (.4, .4)
    saved = db.data['legacy-bid-recovery']
    assert saved['keywords'] == [{'id': 'k', 'before': .14, 'baseline_before': .4, 'normal': .4}]


def test_bids_not_matching_a_night_cut_are_left_alone(db):
    db.data['keyword-baselines'] = {'baselines': {'k': .4}}
    db.data['ad-group-baselines'] = {'baselines': {'g': .4}}
    amazon = Amazon(.25, .25)
    legacy_tick(amazon)
    assert amazon.bids == (.25, .25)


def test_recovery_runs_once_so_later_owner_cuts_stand(db):
    db.data['keyword-baselines'] = {'baselines': {'k': .4}}
    db.data['ad-group-baselines'] = {'baselines': {'g': .4}}
    amazon = Amazon(.14, .14)
    legacy_tick(amazon)
    amazon.rows['adGroups'][0]['defaultBid'] = amazon.rows['keywords'][0]['bid'] = .14
    # .14 is also a scheduled value, but it was set after the one-time repair.
    db.data['profit-write-guard']['daypart_restore'] = {}
    legacy_tick(amazon)
    assert amazon.bids == (.14, .14)


@pytest.mark.parametrize('current', [.26, .3, .1])
def test_low_harvest_baseline_is_repaired(db, current):
    db.data['keyword-baselines'] = {'baselines': {'k': .26}}
    amazon = Amazon(.4, current)
    amazon.rows['campaigns'][0]['name'] = 'Kelp | MANUAL EXACT | 2026-10-01'
    legacy_tick(amazon)
    assert db.data['keyword-baselines']['baselines']['k'] == .75
    assert amazon.bids[1] <= .42


def test_ambiguous_product_or_foreign_campaign_is_not_guessed(db):
    db.data['keyword-baselines'] = {'baselines': {'k': .26}}
    amazon = Amazon(.4, .26)
    legacy_tick(amazon)  # Campaign was not named by this app.
    assert db.data['keyword-baselines']['baselines']['k'] == .26
    db.data.pop('profit-write-guard')
    amazon.rows['campaigns'][0]['name'] = 'Kelp | MANUAL EXACT | 2026-10-01'
    legacy_tick(amazon, products=(PRODUCT, {**PRODUCT, 'Product_ID': 'p2', 'Suggested_Bid': '.98'}))
    assert db.data['keyword-baselines']['baselines']['k'] == .26


def test_repair_failure_does_not_stop_retuning(db):
    amazon = Amazon()
    with patch('optimize_campaigns.load_products', side_effect=RuntimeError('sheet down')) as sheet:
        assert tick(amazon, 'TAPER', NEW)['success'] is True
    sheet.assert_called_once()
    assert amazon.bids == (.18, .18)
    assert 'legacy_recovery_at' not in db.data['profit-write-guard']


def test_stuck_asin_target_waits_for_guard_then_recovers(db):
    amazon = Amazon()
    amazon.rows['campaigns'][0]['name'] = opportunity._campaign_name('Kelp', 'p1', 'ASIN', 'B0AAAAAAA1')
    amazon.rows['targetingClauses'] = [{'campaignId': 'c', 'adGroupId': 'g', 'targetId': 't', 'state': 'ENABLED', 'bid': .26}]
    legacy_tick(amazon)
    # Default exploration allows an immediate raise up to the economic ceiling.
    assert amazon.rows['targetingClauses'][0]['bid'] <= .42
    set_policy(db.data, exploration_cvr=.03)
    legacy_tick(amazon)
    assert amazon.rows['targetingClauses'][0]['bid'] <= .42
    assert db.data['legacy-bid-recovery']['targets_pending'] == []


def test_new_asin_target_at_night_starts_at_normal_bid(db):
    set_policy(db.data, exploration_cvr=.03)
    amazon = Amazon(empty=True)
    with patch.object(budget_dayparting, 'get_budget_protection_mode', return_value='PROTECT'):
        opportunity.launch_opportunity(amazon, {**ITEM, 'suggested_bid': .28, 'target_type': 'ASIN', 'target': 'B0AAAAAAA1'})
    assert amazon.rows['targetingClauses'][0]['bid'] == .28
    assert amazon.rows['adGroups'][0]['defaultBid'] == .1


# ---- dashboard launches --------------------------------------------------

@pytest.mark.parametrize('mode', ['PRIME', 'PROTECT', 'TAPER'])
def test_launch_form_bid_is_not_adjusted_twice(mode):
    import server
    with patch.object(budget_dayparting, 'get_budget_protection_mode', return_value=mode):
        product = server._enrich_product_bid(None, None, None, PRODUCT, {'suggested_bid': .75, 'title': 'Kelp'})
        assert product['launch_bid'] == .75
        assert product['suggested_bid'] != .75  # Still shows the current-hour bid.
        client = MagicMock()
        client.get_bid_recommendation.return_value = {'low': .4, 'high': .8, 'suggested': .6}
        product = server._enrich_product_bid(client, 'c', 'g', PRODUCT, {'suggested_bid': .75, 'title': 'Kelp'})
        assert product['launch_bid'] == .6
    page = (Path(__file__).parent / 'templates/dashboard.html').read_text()
    assert 'p.launch_bid||p.suggested_bid' in page


def test_night_dashboard_launch_saves_normal_bids(db, monkeypatch):
    import server
    set_policy(db.data, exploration_cvr=.03, exploration_daily_budget=25)
    monkeypatch.setenv('DAILY_OPTIMIZER_TOKEN', 't')
    amazon = Amazon(empty=True)
    row = {**PRODUCT, 'Keywords': 'liquid kelp fertilizer'}
    with patch.object(server, 'AmazonAdsClient', return_value=amazon), \
            patch.object(server, 'load_products', return_value=[row]), \
            patch.object(server, '_apply_launch_seed_negatives', return_value={'details': []}), \
            patch.object(budget_dayparting, 'get_budget_protection_mode', return_value='PROTECT'):
        response = server.api_create_recommended_campaigns(
            {'product_id': 'p1', 'starting_bid': .28, 'daily_budget': 20, 'apply_live': True}, None, 't')
    assert response.status_code == 200, response.body
    records = db.data['profit-write-guard']['daypart_restore']
    exact = amazon.rows['keywords'][0]
    assert exact['bid'] == .1 and records['/sp/keywords:' + exact['keywordId']]['day'] == .28
    assert records['/sp/adGroups:adGroups-1']['day'] == .2
