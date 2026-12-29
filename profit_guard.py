"""One mandatory guard for production Sponsored Products writes.

Serializes account mutations and reserves budget before requests. A failed or
ambiguous write retains its reservation; it never silently frees spending room.
The budget envelope is not an Amazon billing cap: delayed reporting/overdelivery
can exceed it. Spend surveillance pauses campaigns with a configurable buffer.
"""
from __future__ import annotations
import copy
import logging
import math
import time
from contextlib import contextmanager
from datetime import datetime
from uuid import uuid4

from automation_store import GCSState, StateBusy, wait_locked
from profit_intelligence import (ET, Policy, cpc_ceiling, mature_rows, learned_multiplier, pacing, totals, economics,
                                 inventory_factor)

logger = logging.getLogger(__name__)
LOCK_WAIT_SECONDS = 45
NIGHT_MODES = ('TAPER', 'PROTECT')
DAYPART_MODES = ('PRIME',) + NIGHT_MODES

ENDPOINTS = {'/sp/campaigns': ('campaigns', 'campaignId'),
             '/sp/adGroups': ('adGroups', 'adGroupId'),
             '/sp/keywords': ('keywords', 'keywordId'),
             '/sp/targets': ('targetingClauses', 'targetId'),
             '/sp/productAds': ('productAds', 'adId')}


class GuardBlocked(RuntimeError):
    pass


def recovery_bid(records, endpoint, entity_id, current):
    """Bid held before the scheduled night cut, or the current bid if none applies.

    A record only counts while the entity still has a bid that dayparting itself
    requested. Any other change (owner, Amazon console, protective control)
    supersedes it, so those changes are never undone.
    """
    record = records.get(f'{endpoint}:{entity_id}') if isinstance(records, dict) else None
    if isinstance(record, dict) and round(float(current), 2) in record.get('night', []):
        return max(float(current), float(record['day']))
    return float(current)


@contextmanager
def creating_with_normal_bid(client, normal_bid):
    """Tell the guard the undiscounted bid of entities created during night hours."""
    previous = getattr(client, 'profit_normal_bid', None)
    client.profit_normal_bid = normal_bid
    try:
        yield
    finally:
        client.profit_normal_bid = previous


def record_night_cuts(records, guard, endpoint, rows):
    """Remember pre-night bids before Amazon receives the reductions."""
    _, id_key = ENDPOINTS[endpoint]
    bid_key = 'defaultBid' if endpoint == '/sp/adGroups' else 'bid'
    for row in rows:
        old = guard.old_entity(endpoint, row, 'PUT').get(bid_key)
        if bid_key not in row or old is None:
            continue
        key, old, new = f'{endpoint}:{row[id_key]}', round(float(old), 2), round(float(row[bid_key]), 2)
        record = records.get(key) or {}
        continuing = old in record.get('night', [])
        if not continuing and new >= old:
            continue
        # Attempts are kept because an ambiguous write may or may not have landed.
        records[key] = {'day': record['day'] if continuing else old, 'at': guard.now,
                        'night': ((record['night'] if continuing else []) + [new])[-8:]}


def record_created_bids(records, endpoint, rows, response, normal_bid, now):
    key, id_key = ENDPOINTS[endpoint]
    bid_key = 'defaultBid' if endpoint == '/sp/adGroups' else 'bid'
    added = False
    for position, item in enumerate(response.get(key, {}).get('success', [])):
        nested = item.get(key[:-1]) or {}
        entity_id = item.get(id_key) or nested.get(id_key)
        index = item.get('index', position)
        if not entity_id or not 0 <= index < len(rows):
            continue
        bid = round(float(rows[index].get(bid_key) or 0), 2)
        if 0 < bid < normal_bid:
            records[f'{endpoint}:{entity_id}'] = {'day': round(normal_bid, 2), 'night': [bid], 'at': now}
            added = True
    return added


def resolve_launch_product(products, asin, sku):
    """Resolve exact identity before creating any Amazon campaign objects."""
    asin, sku = str(asin or '').strip(), str(sku or '').strip()
    product = products.get(asin) if asin else None
    if not asin and sku:
        matches = [p for p in products.values() if p.get('sku') == sku]
        product = matches[0] if len(matches) == 1 else None
    if not product:
        raise ValueError('Launch blocked: no verified product costs mapped for ASIN '
                         + (asin or '(missing)') + '. Verify this product in the Profit dashboard before launching.')
    if not product.get('sku') or not product.get('asin'):
        raise ValueError('Launch blocked: verified product is missing its Amazon SKU or ASIN')
    return product


def amount(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise GuardBlocked('Invalid money amount')
    return number


def budget(row):
    value = row.get('budget', {})
    if isinstance(value, dict):
        if value.get('budgetType', 'DAILY') != 'DAILY':
            raise GuardBlocked('Only daily campaign budgets are supported')
        return amount(value.get('budget', 0))
    return amount(row.get('dailyBudget', value or 0))


def restrictive_only(method, rows):
    return method == 'PUT' and all(
        set(r) <= {'campaignId', 'adGroupId', 'keywordId', 'targetId', 'adId', 'state'}
        and r.get('state') in ('PAUSED', 'ARCHIVED') for r in rows)


class Guard:
    def __init__(self, client, data, policy, ledger, now):
        self.client, self.data, self.policy, self.ledger, self.now = client, data, policy, ledger, now
        self.campaigns = {str(r['campaignId']): r for r in client.list_campaigns()}
        self.groups = {str(r['adGroupId']): r for r in client.list_all('/sp/adGroups/list', 'adGroups')}
        self.ads, self.entities = {}, {}
        self.reservations = {}
        self.adjustments = []
        self.daypart = None

    def campaign_products(self, cid):
        if cid not in self.ads:
            self.ads[cid] = self.client.list_product_ads(cid)
        products = self.data.get('products', {})
        result = []
        for ad in self.ads[cid]:
            if ad.get('state') == 'ARCHIVED':
                continue
            p = products.get(str(ad.get('asin') or ''))
            if not p and ad.get('sku'):
                matches = [v for v in products.values() if v['sku'] == ad['sku']]
                p = matches[0] if len(matches) == 1 else None
            if not p:
                raise GuardBlocked('Product ad lacks verified ASIN economics: ' + cid)
            if p not in result:
                result.append(p)
        # Explicit launch context, never a fuzzy campaign-name match.
        launch = getattr(self.client, 'profit_product_asin', None)
        if not result and launch and self.campaigns.get(cid, {}).get('state') == 'PAUSED':
            p = products.get(launch)
            if p:
                result.append(p)
        if not result:
            raise GuardBlocked('No verified products mapped to campaign: ' + cid)
        return result

    def old_entity(self, endpoint, row, method):
        key, id_key = ENDPOINTS[endpoint]
        if method == 'POST':
            return {}
        rid = str(row.get(id_key) or '')
        if endpoint == '/sp/campaigns':
            old = self.campaigns.get(rid)
        elif endpoint == '/sp/adGroups':
            old = self.groups.get(rid)
        else:
            if endpoint not in self.entities:
                # Global listing prevents callers from spoofing campaignId on updates.
                self.entities[endpoint] = {str(r[id_key]): r for r in self.client.list_all(endpoint + '/list', key)}
            old = self.entities[endpoint].get(rid)
        if old is None:
            raise GuardBlocked('Cannot verify existing entity: ' + rid)
        if row.get('campaignId') and old.get('campaignId') and str(row['campaignId']) != str(old['campaignId']):
            raise GuardBlocked('Campaign/entity mismatch')
        if row.get('adGroupId') and old.get('adGroupId') and str(row['adGroupId']) != str(old['adGroupId']):
            raise GuardBlocked('Ad-group/entity mismatch')
        return old

    def ceiling(self, cid, row=None):
        if not self.policy:
            raise GuardBlocked('Configure the profit policy before increasing spend')
        row = row or {}
        filters = {'campaign_id': cid, 'grain': 'campaign'}
        if row.get('keywordId'):
            filters.update(grain='keyword', keyword_id=str(row['keywordId']))
        elif row.get('targetId'):
            filters.update(grain='keyword', target_id=str(row['targetId']))
        rows = mature_rows(self.data, self.policy, self.now, **filters)
        # All advertised ASINs must be viable. Use the most conservative ceiling.
        try:
            caps = [cpc_ceiling(p, rows, self.policy, self.now)['max_cpc'] for p in self.campaign_products(cid)]
        except ValueError as exc:
            raise GuardBlocked(str(exc)) from exc
        return min(caps)

    def effective_factor(self, campaign):
        bidding = campaign.get('dynamicBidding') or {}
        strategy = bidding.get('strategy', 'LEGACY_FOR_SALES')
        # Conservatively allow 2x Amazon dynamic uplift; unknown strategies fail closed.
        if strategy not in ('LEGACY_FOR_SALES', 'AUTO_FOR_SALES', 'MANUAL'):
            raise GuardBlocked('Unsupported Amazon bidding strategy')
        dynamic = 2. if strategy == 'AUTO_FOR_SALES' else 1.
        adjustments = bidding.get('placementBidding') or []
        allowed = {'PLACEMENT_TOP', 'PLACEMENT_REST_OF_SEARCH', 'PLACEMENT_PRODUCT_PAGE'}
        for a in adjustments:
            if a.get('placement') not in allowed or amount(a.get('percentage', 0)) > 900:
                raise GuardBlocked('Unsupported placement adjustment')
        # Audience/rule bidding requires a separate verified bound.
        if set(bidding) - {'strategy', 'placementBidding'} or campaign.get('budgetRules'):
            raise GuardBlocked('Unbounded Amazon bidding/budget rule')
        return dynamic * (1 + max([amount(a.get('percentage', 0)) for a in adjustments] or [0]) / 100)

    def account_room(self, cid, proposed):
        if not self.policy:
            raise GuardBlocked('Account daily limit is not configured')
        pace = pacing(self.data, self.policy, self.now)
        # Exploration-sized budgets may start without a fresh spend snapshot so ads can run.
        under_exploration = proposed <= (self.policy.exploration_daily_budget or 5)
        if not pace['fresh'] and not under_exploration:
            raise GuardBlocked('Fresh complete account spend report required for increases')
        if pace['stop']:
            raise GuardBlocked('Account spend stop threshold reached')
        today = datetime.fromtimestamp(self.now, ET).date().isoformat()
        saved = self.ledger.get('budget_days', {}).get(today, {})
        envelope = {k: budget(c) for k, c in self.campaigns.items() if c.get('state') == 'ENABLED'}
        for k, value in {**saved, **self.reservations}.items():
            envelope[k] = max(envelope.get(k, 0), value)
        envelope[cid] = max(envelope.get(cid, 0), proposed)
        # Include observed spend from campaigns outside the enabled/reserved envelope.
        outside_spend = sum(r['spend'] for r in self.data.get('metrics', [])
                            if r['grain'] == 'campaign' and r['date'] == today and r['campaign_id'] not in envelope)
        if sum(envelope.values()) + outside_spend > self.policy.daily_limit + 1e-8:
            raise GuardBlocked('Aggregate enabled/reserved budgets exceed the account daily limit')
        self.reservations[cid] = envelope[cid]

    def verify_budget_growth(self, cid, proposed):
        if not self.policy:
            raise GuardBlocked('Profit policy required')
        rows = mature_rows(self.data, self.policy, self.now, grain='campaign', campaign_id=cid)
        t = totals(rows)
        target = min(economics(p, self.policy, self.now)['target_acos'] for p in self.campaign_products(cid))
        proven = t['clicks'] >= self.policy.minimum_clicks and t['orders'] >= 3 and t['sales'] > 0 and t['spend'] <= t['sales'] * target
        permitted = all(
            proposed <= self.policy.product_exploration[p['asin']].daily_budget
            if p['asin'] in self.policy.product_exploration else
            self.policy.exploration_cvr > 0 and proposed <= self.policy.exploration_daily_budget
            for p in self.campaign_products(cid))
        if not proven and not permitted:
            raise GuardBlocked('Budget growth needs mature profitable demand or an explicitly bounded exploration budget')

    def verify_activation(self, cid, campaign):
        cap = self.ceiling(cid)
        factor = self.effective_factor(campaign)
        if cap < self.policy.min_cpc:
            raise GuardBlocked('Campaign cannot run within its margin/inventory ceiling')
        for group in self.groups.values():
            if str(group.get('campaignId')) == cid and group.get('state') == 'ENABLED':
                if amount(group.get('defaultBid', 0)) * factor > cap + 1e-8:
                    raise GuardBlocked('Reduce ad-group bids before activating/increasing placement')
        for endpoint, key in (('/sp/keywords', 'keywords'), ('/sp/targets', 'targetingClauses')):
            for entity in self.client.list_all(endpoint + '/list', key, {'campaignIdFilter': {'include': [cid]}}):
                if entity.get('state') == 'ENABLED' and entity.get('bid') is not None:
                    if amount(entity['bid']) * factor > self.ceiling(cid, entity) + 1e-8:
                        raise GuardBlocked('Reduce explicit bids before activating/increasing placement')

    def restore_allowance(self, endpoint, row, current, cid, campaign, reason):
        """Undo a scheduled night cut when only conversion evidence is missing.

        Never exceeds the pre-night bid. Stale feeds, lost margin, no stock,
        account limits and unsupported Amazon bidding still block the increase.
        """
        if self.daypart not in DAYPART_MODES or reason != 'insufficient_mature_conversion_data':
            return None
        _, id_key = ENDPOINTS[endpoint]
        day = recovery_bid(self.ledger.get('daypart_restore'), endpoint, row[id_key], current)
        if day <= current:
            return None
        try:
            for product in self.campaign_products(cid):
                if economics(product, self.policy, self.now)['target_acos'] <= 0:
                    return None
                day = min(day, day * inventory_factor(product, self.policy, self.now)[0])
        except ValueError:
            return None
        return min(day, self.policy.max_cpc / self.effective_factor(campaign))

    def prepare(self, method, endpoint, body):
        key, id_key = ENDPOINTS[endpoint]
        result = copy.deepcopy(body)
        for row in result[key]:
            old = self.old_entity(endpoint, row, method)
            merged = {**old, **row}
            cid = str(merged.get('campaignId') or '')
            if not cid and merged.get('adGroupId'):
                cid = str(self.groups.get(str(merged['adGroupId']), {}).get('campaignId') or '')
            if endpoint == '/sp/campaigns':
                if method == 'POST':
                    # Campaigns can only be built paused. Activation verifies real product ads.
                    if row.get('state') != 'PAUSED':
                        raise GuardBlocked('Create campaigns PAUSED, then validate and enable')
                    budget(row)
                    continue
                increased = budget(merged) > budget(old)
                activation = row.get('state') == 'ENABLED' and old.get('state') != 'ENABLED'
                placement = 'dynamicBidding' in row
                if activation or increased or placement:
                    self.verify_activation(cid, merged)
                    if activation or increased:
                        self.verify_budget_growth(cid, budget(merged))
                    self.account_room(cid, budget(merged))
                continue
            if not cid or cid not in self.campaigns:
                raise GuardBlocked('Campaign could not be resolved')
            campaign = self.campaigns[cid]
            bid_key = 'defaultBid' if endpoint == '/sp/adGroups' else 'bid'
            activation = row.get('state') == 'ENABLED' and old.get('state') != 'ENABLED'
            if endpoint == '/sp/productAds':
                if method == 'POST' or activation or set(row) - {'adId', 'campaignId', 'adGroupId', 'state'}:
                    # A new ASIN can invalidate every existing bid: add only while paused.
                    if campaign.get('state') != 'PAUSED':
                        raise GuardBlocked('Pause campaign before adding/enabling product ads')
                    products = self.data.get('products', {})
                    if not any((p['asin'] == row.get('asin') or p['sku'] == row.get('sku')) for p in products.values()):
                        raise GuardBlocked('Product requires verified economics')
                continue
            if bid_key not in row and not activation:
                continue
            current = amount(old.get(bid_key, 0))
            wanted = amount(row.get(bid_key, current))
            try:
                cap = self.ceiling(cid, merged)
                factor = self.effective_factor(campaign)
                cap /= factor
            except GuardBlocked as exc:
                safe_fields = {'campaignId', 'adGroupId', id_key, bid_key}
                if method == 'PUT' and not activation and set(row) <= safe_fields and 0 < wanted <= current:
                    continue  # Reductions remain available on stale/missing data.
                if method == 'PUT' and not activation and set(row) <= safe_fields:
                    allowance = self.restore_allowance(endpoint, row, current, cid, campaign, str(exc))
                    if allowance is not None:
                        self.account_room(cid, budget(campaign))  # Fresh spend, stop and envelope.
                        if self.policy.pacing_enabled:
                            wanted *= pacing(self.data, self.policy, self.now)['multiplier']
                        restored = math.floor(min(wanted, allowance) * 100 + 1e-9) / 100
                        if restored > current:
                            row[bid_key] = restored
                            self.adjustments.append({'id': str(row[id_key]), 'reason': 'night_cut_restored', 'bid': restored})
                            continue
                raise
            pace = pacing(self.data, self.policy, self.now)
            if pace['stop'] or cap < self.policy.min_cpc:
                if method == 'POST':
                    raise GuardBlocked('No safe advertising allowance for new entity')
                row.pop(bid_key, None)
                row['state'] = 'PAUSED'
                self.adjustments.append({'id': str(row.get(id_key, 'new')), 'reason': 'margin_or_inventory_or_account_stop'})
                continue
            if self.policy.pacing_enabled:
                hourly = mature_rows(self.data, self.policy, self.now, grain='hourly', campaign_id=cid)
                wanted *= learned_multiplier(hourly, self.policy, self.now)
                wanted *= pace['multiplier']
            guarded = math.floor(min(wanted, cap) * 100 + 1e-9) / 100
            if guarded < self.policy.min_cpc:
                row.pop(bid_key, None)
                row['state'] = 'PAUSED'
                continue
            if method == 'POST' or activation or guarded > current:
                self.account_room(cid, budget(campaign))
            row[bid_key] = guarded
            if guarded != wanted:
                self.adjustments.append({'id': str(row.get(id_key, 'new')), 'reason': 'economic_ceiling', 'bid': guarded})
        return result


def guarded_write(client, method, endpoint, body, send, *, approved_ad_group_bids=None):
    key, _ = ENDPOINTS[endpoint]
    rows = body.get(key, []) if isinstance(body, dict) else []
    if not rows or not isinstance(rows, list):
        raise GuardBlocked('Expected nonempty mutation batch')
    if approved_ad_group_bids is None and restrictive_only(method, rows):
        return send(body)
    store = GCSState('profit-write-guard')
    with wait_locked(store, LOCK_WAIT_SECONDS) as ledger:
        data = GCSState('profit-data').read()
        raw_policy = GCSState('profit-policy').read().get('policy')
        policy = Policy.model_validate(raw_policy) if raw_policy else None
        # Existing saved policies may still have exploration_cvr=0; floor to the new default
        # so products without mature data can run under the exploration budget.
        if policy is not None and policy.exploration_cvr <= 0:
            policy = policy.model_copy(update={'exploration_cvr': 0.01})
        guard = Guard(client, data, policy, ledger, time.time())
        guard.daypart = getattr(client, 'profit_daypart_mode', None)
        if approved_ad_group_bids is not None:
            expected_bid, approved_bid = approved_ad_group_bids
            if method != 'PUT' or endpoint != '/sp/adGroups' or len(rows) != 1:
                raise GuardBlocked('Expected one ad group bid update')
            old = guard.old_entity(endpoint, rows[0], method)
            if old.get('defaultBid') is None or float(old['defaultBid']) != expected_bid:
                raise GuardBlocked('Current bid changed since preview')
            if str(old.get('state', '')).upper() != 'ENABLED' or str(
                guard.campaigns.get(str(rows[0]['campaignId']), {}).get('state', '')
            ).upper() != 'ENABLED':
                raise GuardBlocked('Campaign or ad group is no longer enabled')
        prepared = guard.prepare(method, endpoint, body)
        if approved_ad_group_bids is not None and prepared[key][0].get('defaultBid') != approved_bid:
            raise GuardBlocked('Economic CPC cap changed the approved bid')
        today = datetime.fromtimestamp(guard.now, ET).date().isoformat()
        days = ledger.setdefault('budget_days', {})
        day = days.setdefault(today, {})
        # Preserve the envelope already exposed today even if another workflow pauses it.
        for cid, campaign in guard.campaigns.items():
            if campaign.get('state') == 'ENABLED':
                day[cid] = max(day.get(cid, 0), budget(campaign))
        for cid, value in guard.reservations.items():
            day[cid] = max(day.get(cid, 0), value)
        ledger['budget_days'] = {k: v for k, v in days.items() if k >= today}
        records = {k: v for k, v in ledger.get('daypart_restore', {}).items()
                   if guard.now - v['at'] < 90 * 86400}
        if method == 'PUT' and guard.daypart in NIGHT_MODES and endpoint in ('/sp/adGroups', '/sp/keywords'):
            record_night_cuts(records, guard, endpoint, prepared[key])
        if records or 'daypart_restore' in ledger:
            ledger['daypart_restore'] = records
        audit_id = str(uuid4())
        audit = {'id': audit_id, 'at': guard.now, 'endpoint': endpoint, 'method': method,
                 'status': 'reserved', 'request': prepared, 'adjustments': guard.adjustments}
        GCSState('profit-audit/' + audit_id).save(audit)
        store.save(ledger)  # Must succeed before Amazon can receive a request.
        try:
            response = send(prepared)
        except Exception:
            audit['status'] = 'unconfirmed'
            GCSState('profit-audit/' + audit_id).save(audit)
            raise
        audit['status'] = 'responded'
        from amazon_results import batch_outcome
        audit['outcome'] = batch_outcome(response, key, len(rows))
        GCSState('profit-audit/' + audit_id).save(audit)
        normal_bid = getattr(client, 'profit_normal_bid', None)
        if method == 'POST' and endpoint in ('/sp/adGroups', '/sp/keywords') and type(normal_bid) in (int, float):
            try:
                if record_created_bids(records, endpoint, prepared[key], response, normal_bid, guard.now):
                    ledger['daypart_restore'] = records
                    store.save(ledger)
            except Exception as exc:
                # Amazon already accepted the entities; do not report that as a failed write.
                logger.warning('Could not save normal bids for new entities: %s', type(exc).__name__)
        response['_profit_guard'] = {'audit_id': audit_id, 'adjustments': guard.adjustments}
        return response


def bid_preflight(client, endpoint, row, *, data=None, policy=None, now=None, daypart=None):
    """Read-only proposal evaluation. Live writes always re-enter guarded_write."""
    data = GCSState('profit-data').read() if data is None else data
    if policy is None:
        raw = GCSState('profit-policy').read().get('policy')
        policy = Policy.model_validate(raw) if raw else None
    now = time.time() if now is None else now
    ledger = {}
    if daypart:
        ledger = {'daypart_restore': GCSState('profit-write-guard').read().get('daypart_restore', {})}
    guard = Guard(client, data, policy, ledger, now)
    guard.daypart = daypart
    key, id_key = ENDPOINTS[endpoint]
    old = guard.old_entity(endpoint, row, 'PUT')
    merged = {**old, **row}
    cid = str(merged.get('campaignId') or '')
    from profit_intelligence import conversion_evidence
    filters = {'campaign_id': cid, 'grain': 'campaign'}
    if merged.get('keywordId'):
        filters.update(grain='keyword', keyword_id=str(merged['keywordId']))
    elif merged.get('targetId'):
        filters.update(grain='keyword', target_id=str(merged['targetId']))
    details = conversion_evidence(data, policy, now, **filters) if policy else {}
    products = guard.campaign_products(cid)
    details['exploration'] = {p['asin']: (
        policy.product_exploration[p['asin']].model_dump() if p['asin'] in policy.product_exploration
        else {'cvr': policy.exploration_cvr, 'daily_budget': policy.exploration_daily_budget}
    ) for p in products} if policy else {}
    result = {'id': str(row.get(id_key, '')), 'evidence': details,
              'policy_target_acos': policy.target_acos if policy else None}
    try:
        result['economic_cpc_cap'] = guard.ceiling(cid, merged)
        result['configured_default_bid_cap'] = result['economic_cpc_cap'] / guard.effective_factor(guard.campaigns[cid])
    except GuardBlocked as exc:
        result['ceiling_reason'] = str(exc)
    # A diagnostic without a proposal asks whether any increase is currently allowed.
    if 'bid' not in row and 'defaultBid' not in row and 'state' not in row:
        bid_key = 'defaultBid' if endpoint == '/sp/adGroups' else 'bid'
        row = {**row, bid_key: float(old.get(bid_key, 0)) + .01}
    try:
        prepared = guard.prepare('PUT', endpoint, {key: [row]})[key][0]
        return {**result, 'status': 'eligible', 'prepared': prepared}
    except GuardBlocked as exc:
        return {**result, 'status': 'blocked', 'reason': str(exc)}


def apply_isolated_bids(client, endpoint, rows, *, apply_live=True, daypart=None):
    """Apply rows independently; daypart marks scheduled, reversible bid changes."""
    previous = getattr(client, 'profit_daypart_mode', None)
    client.profit_daypart_mode = daypart
    try:
        return _apply_isolated_bids(client, endpoint, rows, apply_live, daypart)
    finally:
        client.profit_daypart_mode = previous


def _apply_isolated_bids(client, endpoint, rows, apply_live, daypart):
    """Independent PUTs keep safe reductions available when increases are held.

    No retry is made after an ambiguous response. Each live row still passes the
    account-wide guarded writer, which rechecks fresh policy under its lock.
    """
    from amazon_results import batch_outcome
    key, id_key = ENDPOINTS[endpoint]
    counts = dict(blocked=0, accepted=0, rejected=0, unconfirmed=0, busy=0)
    outcomes = []
    for row in rows:
        entry = {'id': str(row.get(id_key, ''))}
        if counts['busy']:
            # Already waited once for the lock; the next scheduled tick retries the rest.
            counts['busy'] += 1
            outcomes.append({**entry, 'status': 'not_sent', 'reason': 'lock_busy'})
            continue
        try:
            if not apply_live:
                check = bid_preflight(client, endpoint, row, daypart=daypart)
                counts['blocked'] += int(check['status'] == 'blocked')
                outcomes.append(check)
                continue
            response = client.put(endpoint, {key: [row]})
            outcome = batch_outcome(response, key, 1)
            for name in ('accepted', 'rejected', 'unconfirmed'):
                counts[name] += outcome[name]
            outcomes.append({**entry, 'status': 'accepted' if outcome['accepted'] else
                             'rejected' if outcome['rejected'] else 'unconfirmed',
                             'adjustments': response.get('_profit_guard', {}).get('adjustments', [])})
        except GuardBlocked as exc:
            counts['blocked'] += 1
            outcomes.append({**entry, 'status': 'blocked', 'reason': str(exc)})
        except StateBusy:
            # Raised before anything is sent to Amazon.
            counts['busy'] += 1
            outcomes.append({**entry, 'status': 'not_sent', 'reason': 'lock_busy'})
        except Exception as exc:
            # Request/transport/storage errors must never be mislabeled safety holds.
            counts['unconfirmed'] += 1
            outcomes.append({**entry, 'status': 'unconfirmed', 'error_type': type(exc).__name__})
    failed = counts['rejected'] + counts['unconfirmed'] + counts['busy']
    status = ('execution_failure' if counts['rejected'] or counts['unconfirmed'] else
              'lock_busy' if counts['busy'] else 'safety_hold' if counts['blocked'] else 'completed')
    return {**counts, 'submitted': len(rows), 'outcomes': outcomes,
            'failed': failed, 'success': not failed, 'status': status}
