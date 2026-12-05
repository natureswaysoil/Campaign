"""Safe categories for scheduled bid hold summaries."""

ECONOMIC_HOLDS = {
    'insufficient_mature_conversion_data',
    'missing_or_stale_inventory',
    'missing_or_stale_sales_velocity',
    'stale_economics',
    'stale_price_or_fees',
}
HOLD_REASONS = {
    'Configure the profit policy before increasing spend': 'missing_profit_policy',
    'Account daily limit is not configured': 'missing_daily_limit',
    'Fresh complete account spend report required for increases': 'stale_account_spend',
    'Account spend stop threshold reached': 'account_spend_stop',
    'Aggregate enabled/reserved budgets exceed the account daily limit': 'daily_budget_limit',
}
HOLD_CATEGORIES = ECONOMIC_HOLDS | set(HOLD_REASONS.values()) | {
    'missing_verified_asin_economics', 'other_safety_hold',
}


def hold_category(reason):
    if not isinstance(reason, str):
        return 'other_safety_hold'
    if reason in ECONOMIC_HOLDS:
        return reason
    if reason.startswith(('Product ad lacks verified ASIN economics: ',
                          'No verified products mapped to campaign: ')):
        return 'missing_verified_asin_economics'
    return HOLD_REASONS.get(reason, 'other_safety_hold')
