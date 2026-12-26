"""One-time recovery of bids that scheduled night cuts lowered before records existed.

Only bids matching a value the scheduler itself would have written are touched.
This stores a recovery ceiling; daytime retuning, ACOS rules and the profit guard
still decide each increase. The before/after list is saved for review in
`legacy-bid-recovery.json`.
"""
import logging
import time

from automation_store import GCSState, wait_locked
from profit_guard import LOCK_WAIT_SECONDS, apply_isolated_bids, recovery_bid

logger = logging.getLogger(__name__)
TARGET_RETRY_SECONDS = 7 * 86400


def product_bid(name, products, sanitize):
    """Normal bid for a campaign this app named; None when not exactly one value fits."""
    found = set()
    parts = name.split(' | ')
    for product in products:
        title = sanitize(str(product.get('title') or 'Product'))
        launch = name.startswith(title[:70] + ' | ') and '| MANUAL EXACT |' in name
        test = (name.startswith(title[:46] + ' | OPPORTUNITY ') and len(parts) > 2
                and parts[-3] == sanitize(str(product.get('product_id') or ''))[:18])
        if (launch or test) and float(product.get('suggested_bid') or 0) > 0:
            found.add(round(float(product['suggested_bid']), 2))
    return found.pop() if len(found) == 1 else None


def build_plan(client, ad_groups, keyword_baselines, group_baselines, recommendations, products, sanitize, target_bid):
    def night(normal):
        return {target_bid(normal, 'PROTECT'), target_bid(normal, 'TAPER')}

    plan = {'keywords': [], 'adGroups': [], 'targets': []}
    names = {str(c['campaignId']): str(c.get('name') or '') for c in client.list_campaigns()
             if c.get('state') == 'ENABLED'}
    for group in ad_groups:
        gid, bid = str(group['adGroupId']), round(float(group.get('defaultBid') or 0), 2)
        normal = float(group_baselines.get(gid) or 0)
        if not 0 < bid < normal:
            continue
        # Ad groups follow Amazon's suggestion, which drifts slightly between nights.
        suggested = float(recommendations.get(gid, {}).get('suggested') or 0)
        near = suggested and any(abs(bid - value) <= .15 * value for value in night(suggested))
        if bid in night(normal) or near:
            plan['adGroups'].append({'id': gid, 'before': bid, 'normal': round(normal, 2)})
    group_ids = {str(g['adGroupId']) for g in ad_groups}
    for cid in sorted({str(g['campaignId']) for g in ad_groups} & set(names)):
        product = product_bid(names[cid], products, sanitize)
        for keyword in client.list_keywords(cid):
            if (keyword.get('state') != 'ENABLED' or keyword.get('bid') is None
                    or str(keyword.get('adGroupId')) not in group_ids):
                continue
            kid, bid = str(keyword['keywordId']), round(float(keyword['bid']), 2)
            normal = round(float(keyword_baselines.get(kid, bid)), 2)
            entry = {'id': kid, 'before': bid, 'baseline_before': normal}
            if (product and normal < product and normal in night(product)
                    and bid in night(normal) | {normal, target_bid(normal, 'PRIME')}):
                # Created at a night bid that was then saved as its normal bid.
                plan['keywords'].append({**entry, 'normal': product})
            elif bid < normal and bid in night(normal):
                plan['keywords'].append({**entry, 'normal': normal})
        if product and '| OPPORTUNITY ASIN |' in names[cid]:
            for target in client.list_targets(cid):
                bid = round(float(target.get('bid') or 0), 2)
                if target.get('state') == 'ENABLED' and bid < product and bid in night(product):
                    plan['targets'].append({'id': str(target['targetId']), 'campaignId': cid,
                                            'before': bid, 'normal': product})
    return plan


def run_once(client, ad_groups, group_baselines, recommendations, load_products, sanitize, target_bid):
    """Save recovery records once. Returns the plan, or None if already done."""
    guard_store = GCSState('profit-write-guard')
    if guard_store.read().get('legacy_recovery_at'):
        return None
    products = load_products()
    baselines_store = GCSState('keyword-baselines')
    with baselines_store.locked() as state:
        baselines = state.setdefault('baselines', {})
        plan = build_plan(client, ad_groups, baselines, group_baselines, recommendations,
                          products, sanitize, target_bid)
        # Review list first, so nothing changes without a saved "before" value.
        now = time.time()
        GCSState('legacy-bid-recovery').save({**plan, 'at': now, 'targets_pending': plan['targets']})
        with wait_locked(guard_store, LOCK_WAIT_SECONDS) as ledger:
            records = ledger.setdefault('daypart_restore', {})
            for endpoint, rows in (('/sp/adGroups', plan['adGroups']), ('/sp/keywords', plan['keywords'])):
                for row in rows:
                    if recovery_bid(records, endpoint, row['id'], row['before']) <= row['before']:
                        records[f"{endpoint}:{row['id']}"] = {'day': row['normal'], 'night': [row['before']], 'at': now}
            for row in plan['keywords']:
                baselines[row['id']] = row['normal']
            baselines_store.save(state)
            ledger['legacy_recovery_at'] = now
            guard_store.save(ledger)
    logger.info('Legacy bid recovery: %s', {key: len(rows) for key, rows in plan.items()})
    return plan


def raise_pending_targets(client):
    """ASIN targets have no bid schedule, so restore them directly during prime hours."""
    store = GCSState('legacy-bid-recovery')
    state = store.read()
    pending = state.get('targets_pending')
    if not pending:
        return
    remaining = []
    if time.time() - state['at'] < TARGET_RETRY_SECONDS:
        current = {str(t['targetId']): t for cid in {r['campaignId'] for r in pending} for t in client.list_targets(cid)}
        for row in pending:
            target = current.get(row['id'], {})
            if target.get('state') != 'ENABLED' or round(float(target.get('bid') or 0), 2) != row['before']:
                continue  # Changed since; leave it alone.
            result = apply_isolated_bids(client, '/sp/targets', [{'targetId': row['id'], 'bid': row['normal']}])
            if not result['accepted']:
                remaining.append(row)
    state['targets_pending'] = remaining
    store.save(state)
