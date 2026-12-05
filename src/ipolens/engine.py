"""Turn cited facts into formula results.

A fact is usable only when its citation checked out and it is not in conflict
with another source. Anything else blocks the formula. The block is a result
with a reason, not a guessed number. Derived figures such as post-issue shares
carry the field ids of the cited inputs they were built from.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ipolens import formulas
from ipolens.field_schema import (
    FINANCIAL_FIELDS,
    display_fact_key,
    fact_key,
    split_fact_key,
)

ENGINE_VERSION = "1"
FORMULA_VERSION = "1"


@dataclass(frozen=True, slots=True)
class Fact:
    status: str
    numeric: Decimal | None = None
    text: str | None = None
    field_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EngineResult:
    formula_id: str
    formula_version: str
    metric: str
    expression: str
    period: str
    unit: str
    result: Decimal | None
    exception_status: str
    reason: str | None
    inputs: dict[str, Any]
    field_links: tuple[tuple[str, str], ...]


def run_engine(facts: dict[str, Fact]) -> list[EngineResult]:
    results: list[EngineResult] = []
    working = dict(facts)

    shares = _shares(working)
    results.append(shares)
    if shares.exception_status == "none" and shares.result is not None:
        working[fact_key("post_issue_shares")] = Fact(
            status="usable",
            numeric=shares.result,
            field_ids=_ids_for(working, ("pre_issue_shares", "fresh_issue_shares")),
        )

    lower = _market_cap(working, "lower")
    upper = _market_cap(working, "upper")
    results.extend([lower, upper])
    if lower.exception_status == "none" and lower.result is not None:
        working[fact_key("post_issue_mcap_lower")] = Fact(
            status="usable",
            numeric=lower.result,
            field_ids=lower_ids(lower),
        )
    if upper.exception_status == "none" and upper.result is not None:
        working[fact_key("post_issue_mcap_upper")] = Fact(
            status="usable",
            numeric=upper.result,
            field_ids=lower_ids(upper),
        )

    latest = latest_fiscal_year(working)
    results.append(_price_earnings(working, "lower", latest))
    results.append(_price_earnings(working, "upper", latest))
    results.append(_ev_ebitda(working, "lower", latest))
    results.append(_ev_ebitda(working, "upper", latest))
    results.append(_price_book(working, "lower", latest))
    results.append(_price_book(working, "upper", latest))

    for period in fiscal_periods(working):
        results.append(_ronw(working, period))
        results.append(_roce(working, period))
        results.append(_debt_equity(working, period))
        results.append(_margin(working, "ebitda_margin", "ebitda", period, "EBITDA / revenue * 100"))
        results.append(_margin(working, "pat_margin", "pat", period, "PAT / revenue * 100"))

    results.append(
        _cagr(working, "revenue_cagr_3y", "revenue", "revenue_latest / revenue_oldest, two intervals")
    )
    results.append(_cagr(working, "pat_cagr_3y", "pat", "pat_latest / pat_oldest, two intervals"))
    results.append(_free_float(working))
    results.append(_dilution(working))
    results.append(_fresh_share(working))

    peer_pe = _peer_median(working, "peer_pe_median", "peer_pe", "median of cited peer P/E")
    peer_ev = _peer_median(
        working, "peer_ev_ebitda_median", "peer_ev_ebitda", "median of cited peer EV/EBITDA"
    )
    peer_pb = _peer_median(working, "peer_pb_median", "peer_pb", "median of cited peer P/B")
    results.extend([peer_pe, peer_ev, peer_pb])

    pe_lower = next(item for item in results if item.formula_id == "pe_lower")
    pe_upper = next(item for item in results if item.formula_id == "pe_upper")
    results.append(_premium(pe_lower, peer_pe, "pe_premium_to_peer_median_lower"))
    results.append(_premium(pe_upper, peer_pe, "pe_premium_to_peer_median_upper"))
    return results


def lower_ids(result: EngineResult) -> tuple[str, ...]:
    return tuple(dict.fromkeys(field_id for _, field_id in result.field_links))


def fiscal_periods(facts: dict[str, Fact]) -> list[str]:
    years: set[str] = set()
    for key in facts:
        name, period, _entity = split_fact_key(key)
        if name in FINANCIAL_FIELDS and _is_fy(period):
            years.add(period)
    return sorted(years)


def latest_fiscal_year(facts: dict[str, Fact]) -> str | None:
    periods = fiscal_periods(facts)
    if not periods:
        return None
    return periods[-1]


def _is_fy(period: str) -> bool:
    return len(period) == 6 and period.startswith("FY") and period[2:].isdigit()


def _fmt(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def _ids_for(facts: dict[str, Fact], keys: tuple[str, ...]) -> tuple[str, ...]:
    found: list[str] = []
    for key in keys:
        fact = facts.get(fact_key(key) if "|" not in key else key)
        if fact is not None:
            found.extend(fact.field_ids)
    return tuple(dict.fromkeys(found))


def _snapshot(
    facts: dict[str, Fact], keys: tuple[str, ...]
) -> tuple[dict[str, Any], tuple[tuple[str, str], ...]]:
    inputs: dict[str, Any] = {}
    links: list[tuple[str, str]] = []
    for key in keys:
        label = display_fact_key(key)
        fact = facts.get(key)
        if fact is None:
            inputs[label] = {"value": None, "status": "missing", "field_ids": []}
            continue
        inputs[label] = {
            "value": _fmt(fact.numeric) if fact.numeric is not None else fact.text,
            "status": fact.status,
            "field_ids": list(fact.field_ids),
        }
        for field_id in fact.field_ids:
            links.append((label, field_id))
    return inputs, tuple(links)


def _finish(
    formula_id: str,
    expression: str,
    period: str,
    unit: str,
    *,
    facts: dict[str, Fact],
    keys: tuple[str, ...],
    result: Decimal | None = None,
    exception_status: str = "none",
    reason: str | None = None,
) -> EngineResult:
    inputs, links = _snapshot(facts, keys)
    return EngineResult(
        formula_id=formula_id,
        formula_version=FORMULA_VERSION,
        metric=formula_id,
        expression=expression,
        period=period,
        unit=unit,
        result=result,
        exception_status=exception_status,
        reason=reason,
        inputs=inputs,
        field_links=links,
    )


def _blocked_status(facts: dict[str, Fact], key: str) -> tuple[str, str] | None:
    fact = facts.get(key)
    label = display_fact_key(key)
    if fact is None or fact.status == "missing" or fact.numeric is None:
        return "blocked", f"missing input: {label}"
    if fact.status == "unverified":
        return "blocked", f"unverified input: {label}"
    if fact.status == "conflict":
        return "blocked", f"conflict on input: {label}"
    if fact.status != "usable":
        return "blocked", f"unusable input: {label}"
    return None


def _gate(facts: dict[str, Fact], keys: tuple[str, ...]) -> tuple[str, str] | None:
    for key in keys:
        problem = _blocked_status(facts, key)
        if problem is not None:
            return problem
    return None


def _denominator(value: Decimal) -> tuple[str, str] | None:
    if value == 0:
        return "division_by_zero", "denominator is zero"
    if value < 0:
        return "negative_denominator", "denominator is negative"
    return None


def _shares(facts: dict[str, Fact]) -> EngineResult:
    keys = (fact_key("pre_issue_shares"), fact_key("fresh_issue_shares"))
    expression = "pre_issue_shares + fresh_issue_shares"
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            "post_issue_shares",
            expression,
            "post-issue",
            "shares",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    result = formulas.post_issue_shares(facts[keys[0]].numeric, facts[keys[1]].numeric)  # type: ignore[arg-type]
    return _finish(
        "post_issue_shares", expression, "post-issue", "shares", facts=facts, keys=keys, result=result
    )


def _market_cap(facts: dict[str, Fact], end: str) -> EngineResult:
    price_name = f"price_band_{end}"
    keys = (fact_key(price_name), fact_key("post_issue_shares"))
    expression = f"{price_name} * post_issue_shares"
    formula_id = f"post_issue_mcap_{end}"
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            formula_id,
            expression,
            "post-issue",
            "INR",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    result = formulas.market_cap(facts[keys[0]].numeric, facts[keys[1]].numeric)  # type: ignore[arg-type]
    return _finish(formula_id, expression, "post-issue", "INR", facts=facts, keys=keys, result=result)


def _price_earnings(facts: dict[str, Fact], end: str, latest: str | None) -> EngineResult:
    formula_id = f"pe_{end}"
    expression = f"price_band_{end} / (pat / post_issue_shares)"
    if latest is None:
        keys = (fact_key(f"price_band_{end}"), fact_key("post_issue_shares"))
        return _finish(
            formula_id,
            expression,
            "latest",
            "ratio",
            facts=facts,
            keys=keys,
            exception_status="blocked",
            reason="missing input: pat",
        )
    keys = (fact_key(f"price_band_{end}"), fact_key("post_issue_shares"), fact_key("pat", latest))
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            formula_id,
            expression,
            latest,
            "ratio",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    pat = facts[keys[2]].numeric
    shares = facts[keys[1]].numeric
    assert pat is not None and shares is not None
    for label, denom in (("post_issue_shares", shares), ("pat", pat)):
        bad = _denominator(denom)
        if bad:
            return _finish(
                formula_id,
                expression,
                latest,
                "ratio",
                facts=facts,
                keys=keys,
                exception_status=bad[0],
                reason=f"{bad[1]}: {label}",
            )
    result = formulas.price_to_earnings(facts[keys[0]].numeric, pat, shares)  # type: ignore[arg-type]
    return _finish(formula_id, expression, latest, "ratio", facts=facts, keys=keys, result=result)


def _ev_ebitda(facts: dict[str, Fact], end: str, latest: str | None) -> EngineResult:
    formula_id = f"ev_ebitda_{end}"
    expression = "(post_issue_mcap + total_borrowings - cash) / ebitda"
    if latest is None:
        return _finish(
            formula_id,
            expression,
            "latest",
            "ratio",
            facts=facts,
            keys=(fact_key(f"post_issue_mcap_{end}"),),
            exception_status="blocked",
            reason="missing input: ebitda",
        )
    keys = (
        fact_key(f"post_issue_mcap_{end}"),
        fact_key("total_borrowings", latest),
        fact_key("cash", latest),
        fact_key("ebitda", latest),
    )
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            formula_id,
            expression,
            latest,
            "ratio",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    ebitda = facts[keys[3]].numeric
    assert ebitda is not None
    bad = _denominator(ebitda)
    if bad:
        return _finish(
            formula_id,
            expression,
            latest,
            "ratio",
            facts=facts,
            keys=keys,
            exception_status=bad[0],
            reason=f"{bad[1]}: ebitda",
        )
    result = formulas.ev_to_ebitda(
        facts[keys[0]].numeric,  # type: ignore[arg-type]
        facts[keys[1]].numeric,  # type: ignore[arg-type]
        facts[keys[2]].numeric,  # type: ignore[arg-type]
        ebitda,
    )
    return _finish(formula_id, expression, latest, "ratio", facts=facts, keys=keys, result=result)


def _price_book(facts: dict[str, Fact], end: str, latest: str | None) -> EngineResult:
    formula_id = f"pb_{end}"
    expression = "post_issue_mcap / net_worth"
    if latest is None:
        return _finish(
            formula_id,
            expression,
            "latest",
            "ratio",
            facts=facts,
            keys=(fact_key(f"post_issue_mcap_{end}"),),
            exception_status="blocked",
            reason="missing input: net_worth",
        )
    keys = (fact_key(f"post_issue_mcap_{end}"), fact_key("net_worth", latest))
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            formula_id,
            expression,
            latest,
            "ratio",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    net_worth = facts[keys[1]].numeric
    assert net_worth is not None
    bad = _denominator(net_worth)
    if bad:
        return _finish(
            formula_id,
            expression,
            latest,
            "ratio",
            facts=facts,
            keys=keys,
            exception_status=bad[0],
            reason=f"{bad[1]}: net_worth",
        )
    result = formulas.price_to_book(facts[keys[0]].numeric, net_worth)  # type: ignore[arg-type]
    return _finish(formula_id, expression, latest, "ratio", facts=facts, keys=keys, result=result)


def _year_ratio(
    facts: dict[str, Fact],
    formula_id: str,
    expression: str,
    period: str,
    unit: str,
    keys: tuple[str, ...],
    denom_key: str,
    compute: Any,
) -> EngineResult:
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            formula_id,
            expression,
            period,
            unit,
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    denom = facts[denom_key].numeric
    assert denom is not None
    bad = _denominator(denom)
    if bad:
        return _finish(
            formula_id,
            expression,
            period,
            unit,
            facts=facts,
            keys=keys,
            exception_status=bad[0],
            reason=f"{bad[1]}: {display_fact_key(denom_key)}",
        )
    return _finish(
        formula_id,
        expression,
        period,
        unit,
        facts=facts,
        keys=keys,
        result=compute(),
    )


def _ronw(facts: dict[str, Fact], period: str) -> EngineResult:
    keys = (fact_key("pat", period), fact_key("net_worth", period))
    return _year_ratio(
        facts,
        "ronw",
        "PAT / net_worth * 100",
        period,
        "percent",
        keys,
        keys[1],
        lambda: formulas.return_on_net_worth(facts[keys[0]].numeric, facts[keys[1]].numeric),  # type: ignore[arg-type]
    )


def _roce(facts: dict[str, Fact], period: str) -> EngineResult:
    keys = (fact_key("ebit", period), fact_key("net_worth", period), fact_key("total_borrowings", period))
    expression = "EBIT / (net_worth + total_borrowings) * 100"

    def compute() -> Decimal:
        net_worth = facts[keys[1]].numeric
        borrowings = facts[keys[2]].numeric
        assert net_worth is not None and borrowings is not None
        return formulas.return_on_capital_employed(facts[keys[0]].numeric, net_worth, borrowings)  # type: ignore[arg-type]

    problem = _gate(facts, keys)
    if problem:
        return _finish(
            "roce",
            expression,
            period,
            "percent",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    capital = facts[keys[1]].numeric + facts[keys[2]].numeric  # type: ignore[operator]
    bad = _denominator(capital)
    if bad:
        return _finish(
            "roce",
            expression,
            period,
            "percent",
            facts=facts,
            keys=keys,
            exception_status=bad[0],
            reason=f"{bad[1]}: net_worth + total_borrowings",
        )
    return _finish("roce", expression, period, "percent", facts=facts, keys=keys, result=compute())


def _debt_equity(facts: dict[str, Fact], period: str) -> EngineResult:
    keys = (fact_key("total_borrowings", period), fact_key("net_worth", period))
    return _year_ratio(
        facts,
        "debt_equity",
        "total_borrowings / net_worth",
        period,
        "ratio",
        keys,
        keys[1],
        lambda: formulas.debt_to_equity(facts[keys[0]].numeric, facts[keys[1]].numeric),  # type: ignore[arg-type]
    )


def _margin(
    facts: dict[str, Fact],
    formula_id: str,
    numerator_name: str,
    period: str,
    expression: str,
) -> EngineResult:
    keys = (fact_key(numerator_name, period), fact_key("revenue", period))
    return _year_ratio(
        facts,
        formula_id,
        expression,
        period,
        "percent",
        keys,
        keys[1],
        lambda: formulas.margin(facts[keys[0]].numeric, facts[keys[1]].numeric),  # type: ignore[arg-type]
    )


def _cagr_window(periods: list[str]) -> tuple[str, str, str] | None:
    if len(periods) < 3:
        return None
    years = sorted(int(period[2:]) for period in periods)
    latest = years[-1]
    window = [latest - 2, latest - 1, latest]
    if years[-3:] != window:
        return None
    return tuple(f"FY{year}" for year in window)  # type: ignore[return-value]


def _cagr(facts: dict[str, Fact], formula_id: str, field_name: str, expression: str) -> EngineResult:
    periods: list[str] = []
    for key in facts:
        name, period, _entity = split_fact_key(key)
        if name == field_name and _is_fy(period):
            periods.append(period)
    window = _cagr_window(sorted(set(periods)))
    if window is None:
        comparable = [period for period in sorted(set(periods)) if _is_fy(period)]
        status = "blocked"
        reason = f"missing input: {field_name} for three consecutive financial years"
        if len(comparable) >= 3:
            status = "non_comparable_period"
            reason = f"{field_name} years are not three consecutive financial years"
        return _finish(
            formula_id,
            expression,
            "3y",
            "percent",
            facts=facts,
            keys=tuple(fact_key(field_name, period) for period in comparable),
            exception_status=status,
            reason=reason,
        )
    oldest, _middle, latest = window
    keys = (fact_key(field_name, oldest), fact_key(field_name, latest))
    period = f"{oldest}-{latest}"
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            formula_id,
            expression,
            period,
            "percent",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    start = facts[keys[0]].numeric
    end = facts[keys[1]].numeric
    assert start is not None and end is not None
    if start <= 0 or end < 0:
        return _finish(
            formula_id,
            expression,
            period,
            "percent",
            facts=facts,
            keys=keys,
            exception_status="blocked",
            reason=f"{field_name} is not positive, so CAGR is not defined",
        )
    result = formulas.cagr(end, start, 2)
    return _finish(formula_id, expression, period, "percent", facts=facts, keys=keys, result=result)


def _free_float(facts: dict[str, Fact]) -> EngineResult:
    keys = (fact_key("post_issue_public_shares"), fact_key("post_issue_shares"))
    expression = "post_issue_public_shares / post_issue_shares * 100"
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            "post_issue_free_float_pct",
            expression,
            "post-issue",
            "percent",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    shares = facts[keys[1]].numeric
    assert shares is not None
    bad = _denominator(shares)
    if bad:
        return _finish(
            "post_issue_free_float_pct",
            expression,
            "post-issue",
            "percent",
            facts=facts,
            keys=keys,
            exception_status=bad[0],
            reason=f"{bad[1]}: post_issue_shares",
        )
    public = facts[keys[0]].numeric
    assert public is not None
    if public < 0:
        return _finish(
            "post_issue_free_float_pct",
            expression,
            "post-issue",
            "percent",
            facts=facts,
            keys=keys,
            exception_status="blocked",
            reason="public share count is negative",
        )
    result = formulas.free_float_percent(public, shares)
    return _finish(
        "post_issue_free_float_pct",
        expression,
        "post-issue",
        "percent",
        facts=facts,
        keys=keys,
        result=result,
    )


def _dilution(facts: dict[str, Fact]) -> EngineResult:
    keys = (fact_key("promoter_pre_issue_pct"), fact_key("promoter_post_issue_pct"))
    expression = "promoter_pre_issue_pct - promoter_post_issue_pct"
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            "promoter_dilution_pp",
            expression,
            "post-issue",
            "percentage_points",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    result = formulas.promoter_dilution(facts[keys[0]].numeric, facts[keys[1]].numeric)  # type: ignore[arg-type]
    return _finish(
        "promoter_dilution_pp",
        expression,
        "post-issue",
        "percentage_points",
        facts=facts,
        keys=keys,
        result=result,
    )


def _fresh_share(facts: dict[str, Fact]) -> EngineResult:
    keys = (fact_key("fresh_issue"), fact_key("issue_size"))
    expression = "fresh_issue / issue_size * 100"
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            "fresh_issue_share_pct",
            expression,
            "issue",
            "percent",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    total = facts[keys[1]].numeric
    assert total is not None
    bad = _denominator(total)
    if bad:
        return _finish(
            "fresh_issue_share_pct",
            expression,
            "issue",
            "percent",
            facts=facts,
            keys=keys,
            exception_status=bad[0],
            reason=f"{bad[1]}: issue_size",
        )
    result = formulas.fresh_issue_share(facts[keys[0]].numeric, total)  # type: ignore[arg-type]
    return _finish(
        "fresh_issue_share_pct", expression, "issue", "percent", facts=facts, keys=keys, result=result
    )


def _peer_keys(facts: dict[str, Fact], field_name: str) -> list[str]:
    found: list[str] = []
    for key in facts:
        name, _period, entity = split_fact_key(key)
        if name == field_name and entity:
            found.append(key)
    return sorted(found)


def _peer_median(facts: dict[str, Fact], formula_id: str, field_name: str, expression: str) -> EngineResult:
    keys = tuple(_peer_keys(facts, field_name))
    if not keys:
        return _finish(
            formula_id,
            expression,
            "peers",
            "ratio",
            facts=facts,
            keys=(),
            exception_status="blocked",
            reason=f"missing input: {field_name}",
        )
    problem = _gate(facts, keys)
    if problem:
        return _finish(
            formula_id,
            expression,
            "peers",
            "ratio",
            facts=facts,
            keys=keys,
            exception_status=problem[0],
            reason=problem[1],
        )
    values = [facts[key].numeric for key in keys]
    assert all(value is not None for value in values)
    result = formulas.median([value for value in values if value is not None])
    return _finish(formula_id, expression, "peers", "ratio", facts=facts, keys=keys, result=result)


def _premium(issuer: EngineResult, peer: EngineResult, formula_id: str) -> EngineResult:
    expression = "issuer P/E / peer P/E median - 1"
    merged_inputs = {"issuer_pe": _result_input(issuer), "peer_pe_median": _result_input(peer)}
    links = tuple((f"{role}", field_id) for role, field_id in (*issuer.field_links, *peer.field_links))
    if issuer.exception_status != "none" or issuer.result is None:
        return EngineResult(
            formula_id=formula_id,
            formula_version=FORMULA_VERSION,
            metric=formula_id,
            expression=expression,
            period=issuer.period,
            unit="percent",
            result=None,
            exception_status="blocked",
            reason=issuer.reason or "issuer P/E is blocked",
            inputs=merged_inputs,
            field_links=links,
        )
    if peer.exception_status != "none" or peer.result is None:
        return EngineResult(
            formula_id=formula_id,
            formula_version=FORMULA_VERSION,
            metric=formula_id,
            expression=expression,
            period="peers",
            unit="percent",
            result=None,
            exception_status="blocked",
            reason=peer.reason or "peer median is blocked",
            inputs=merged_inputs,
            field_links=links,
        )
    bad = _denominator(peer.result)
    if bad:
        return EngineResult(
            formula_id=formula_id,
            formula_version=FORMULA_VERSION,
            metric=formula_id,
            expression=expression,
            period=issuer.period,
            unit="percent",
            result=None,
            exception_status=bad[0],
            reason=f"{bad[1]}: peer_pe_median",
            inputs=merged_inputs,
            field_links=links,
        )
    result = formulas.premium_to_median(issuer.result, peer.result)
    return EngineResult(
        formula_id=formula_id,
        formula_version=FORMULA_VERSION,
        metric=formula_id,
        expression=expression,
        period=issuer.period,
        unit="percent",
        result=result,
        exception_status="none",
        reason=None,
        inputs=merged_inputs,
        field_links=links,
    )


def _result_input(result: EngineResult) -> dict[str, Any]:
    return {
        "value": _fmt(result.result),
        "status": "usable" if result.exception_status == "none" else result.exception_status,
        "field_ids": list(dict.fromkeys(field_id for _, field_id in result.field_links)),
        "reason": result.reason,
    }
