"""Pure formula functions. Decimal only. No model, no database, no clock.

Each function assumes its caller has already rejected a missing, unverified,
or conflicting input, and has already rejected a zero or negative denominator
when the formula cannot be evaluated. The caller records that rejection.
These functions do not invent a substitute input.
"""

from decimal import Decimal

from ipolens.money import quantize


def post_issue_shares(pre_issue_shares: Decimal, fresh_issue_shares: Decimal) -> Decimal:
    """Shares after the issue. An offer for sale does not add shares."""
    return quantize(pre_issue_shares + fresh_issue_shares)


def market_cap(price_per_share: Decimal, shares: Decimal) -> Decimal:
    return quantize(price_per_share * shares)


def price_to_earnings(price_per_share: Decimal, pat: Decimal, shares: Decimal) -> Decimal:
    """Post-issue P/E on restated PAT. EPS is PAT divided by post-issue shares."""
    earnings_per_share = pat / shares
    return quantize(price_per_share / earnings_per_share)


def enterprise_value(market_cap_value: Decimal, borrowings: Decimal, cash: Decimal) -> Decimal:
    return quantize(market_cap_value + borrowings - cash)


def ev_to_ebitda(market_cap_value: Decimal, borrowings: Decimal, cash: Decimal, ebitda: Decimal) -> Decimal:
    return quantize(enterprise_value(market_cap_value, borrowings, cash) / ebitda)


def price_to_book(market_cap_value: Decimal, net_worth: Decimal) -> Decimal:
    return quantize(market_cap_value / net_worth)


def return_on_net_worth(pat: Decimal, net_worth: Decimal) -> Decimal:
    """PAT / net worth, in percent."""
    return quantize(pat / net_worth * Decimal(100))


def return_on_capital_employed(ebit: Decimal, net_worth: Decimal, borrowings: Decimal) -> Decimal:
    """EBIT / (net worth + total borrowings), in percent. EBITDA is not EBIT."""
    return quantize(ebit / (net_worth + borrowings) * Decimal(100))


def debt_to_equity(borrowings: Decimal, net_worth: Decimal) -> Decimal:
    return quantize(borrowings / net_worth)


def margin(numerator: Decimal, revenue: Decimal) -> Decimal:
    """EBITDA or PAT margin, in percent."""
    return quantize(numerator / revenue * Decimal(100))


def cagr(latest: Decimal, oldest: Decimal, intervals: int) -> Decimal:
    """Compound annual growth over `intervals` steps, in percent.

    Three year-end points are two intervals. FY2022 to FY2024 is intervals=2.
    """
    if intervals <= 0:
        raise ValueError("intervals must be positive")
    if oldest <= 0 or latest < 0:
        raise ValueError("cagr requires a positive start and a non-negative end")
    growth = (latest / oldest) ** (Decimal(1) / Decimal(intervals))
    return quantize((growth - Decimal(1)) * Decimal(100))


def free_float_percent(public_shares: Decimal, post_issue_share_count: Decimal) -> Decimal:
    """Public shares / post-issue shares, in percent. Not 100 minus the promoter percent."""
    return quantize(public_shares / post_issue_share_count * Decimal(100))


def promoter_dilution(pre_issue_percent: Decimal, post_issue_percent: Decimal) -> Decimal:
    """Fall in the printed promoter holding, in percentage points."""
    return quantize(pre_issue_percent - post_issue_percent)


def fresh_issue_share(fresh_issue: Decimal, issue_size: Decimal) -> Decimal:
    """Fresh issue amount / total issue amount, in percent. Not capped."""
    return quantize(fresh_issue / issue_size * Decimal(100))


def median(values: list[Decimal]) -> Decimal:
    if not values:
        raise ValueError("median requires at least one value")
    ordered = sorted(values)
    count = len(ordered)
    mid = count // 2
    if count % 2 == 1:
        return quantize(ordered[mid])
    return quantize((ordered[mid - 1] + ordered[mid]) / 2)


def premium_to_median(issuer: Decimal, peer_median: Decimal) -> Decimal:
    """Issuer multiple / peer median, minus one, in percent. Not an average of the two."""
    return quantize((issuer / peer_median - Decimal(1)) * Decimal(100))
