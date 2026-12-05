"""The engine blocks instead of guessing, and the full fixture matches the hand values."""

from decimal import Decimal

from ipolens.engine import Fact, run_engine
from ipolens.field_schema import fact_key

CRORE = Decimal("10000000")


def _num(value: str, *ids: str) -> Fact:
    return Fact(status="usable", numeric=Decimal(value), field_ids=ids)


def _prospectus_facts() -> dict[str, Fact]:
    facts = {
        fact_key("price_band_lower"): _num("320", "price-l"),
        fact_key("price_band_upper"): _num("337", "price-u"),
        fact_key("pre_issue_shares"): _num("50000000", "pre"),
        fact_key("fresh_issue_shares"): _num("25000000", "fresh-sh"),
        fact_key("post_issue_public_shares"): _num("35000000", "public"),
        fact_key("promoter_pre_issue_pct"): _num("80.00", "pre-pct"),
        fact_key("promoter_post_issue_pct"): _num("53.33", "post-pct"),
        fact_key("fresh_issue"): _num(str(Decimal(800) * CRORE), "fresh"),
        fact_key("issue_size"): _num(str(Decimal(1200) * CRORE), "issue"),
        fact_key("peer_pe", entity_label="Alpha"): _num("25", "pe-a"),
        fact_key("peer_pe", entity_label="Beta"): _num("30", "pe-b"),
        fact_key("peer_ev_ebitda", entity_label="Alpha"): _num("14", "ev-a"),
        fact_key("peer_ev_ebitda", entity_label="Beta"): _num("16", "ev-b"),
        fact_key("peer_pb", entity_label="Alpha"): _num("3.5", "pb-a"),
        fact_key("peer_pb", entity_label="Beta"): _num("4", "pb-b"),
    }
    years = {
        "FY2024": ("500", "100", "80", "60", "250", "50", "20"),
        "FY2023": ("400", "70", "55", "40", "200", "60", "15"),
        "FY2022": ("320", "50", "40", "25", "160", "70", "10"),
    }
    names = ("revenue", "ebitda", "ebit", "pat", "net_worth", "total_borrowings", "cash")
    for period, values in years.items():
        for name, raw in zip(names, values, strict=True):
            facts[fact_key(name, period)] = _num(str(Decimal(raw) * CRORE), f"{name}-{period}")
    return facts


def _index(results):
    return {(item.formula_id, item.period): item for item in results}


def test_full_fixture_matches_hand_values_and_keeps_field_ids():
    results = _index(run_engine(_prospectus_facts()))
    expect = {
        ("post_issue_shares", "post-issue"): "75000000.000000",
        ("post_issue_mcap_lower", "post-issue"): "24000000000.000000",
        ("post_issue_mcap_upper", "post-issue"): "25275000000.000000",
        ("pe_lower", "FY2024"): "40.000000",
        ("pe_upper", "FY2024"): "42.125000",
        ("ev_ebitda_lower", "FY2024"): "24.300000",
        ("ev_ebitda_upper", "FY2024"): "25.575000",
        ("pb_lower", "FY2024"): "9.600000",
        ("pb_upper", "FY2024"): "10.110000",
        ("ronw", "FY2024"): "24.000000",
        ("ronw", "FY2023"): "20.000000",
        ("ronw", "FY2022"): "15.625000",
        ("roce", "FY2024"): "26.666667",
        ("roce", "FY2023"): "21.153846",
        ("roce", "FY2022"): "17.391304",
        ("debt_equity", "FY2024"): "0.200000",
        ("debt_equity", "FY2023"): "0.300000",
        ("debt_equity", "FY2022"): "0.437500",
        ("ebitda_margin", "FY2024"): "20.000000",
        ("ebitda_margin", "FY2023"): "17.500000",
        ("ebitda_margin", "FY2022"): "15.625000",
        ("pat_margin", "FY2024"): "12.000000",
        ("pat_margin", "FY2023"): "10.000000",
        ("pat_margin", "FY2022"): "7.812500",
        ("revenue_cagr_3y", "FY2022-FY2024"): "25.000000",
        ("pat_cagr_3y", "FY2022-FY2024"): "54.919334",
        ("post_issue_free_float_pct", "post-issue"): "46.666667",
        ("promoter_dilution_pp", "post-issue"): "26.670000",
        ("fresh_issue_share_pct", "issue"): "66.666667",
        ("peer_pe_median", "peers"): "27.500000",
        ("peer_ev_ebitda_median", "peers"): "15.000000",
        ("peer_pb_median", "peers"): "3.750000",
        ("pe_premium_to_peer_median_lower", "FY2024"): "45.454545",
        ("pe_premium_to_peer_median_upper", "FY2024"): "53.181818",
    }
    for key, raw in expect.items():
        item = results[key]
        assert item.exception_status == "none", (key, item.reason)
        assert item.result == Decimal(raw)
        assert item.formula_version == "1"
        assert item.field_links
    shares = results[("post_issue_shares", "post-issue")]
    assert {field_id for _role, field_id in shares.field_links} == {"pre", "fresh-sh"}
    # Market cap points at the cited price and the cited share counts, not at a model.
    mcap = results[("post_issue_mcap_lower", "post-issue")]
    assert {field_id for _role, field_id in mcap.field_links} == {"price-l", "pre", "fresh-sh"}


def test_missing_unverified_and_conflict_block_without_a_number():
    facts = _prospectus_facts()
    del facts[fact_key("ebit", "FY2024")]
    facts[fact_key("pat", "FY2024")] = Fact(
        status="unverified", numeric=Decimal("600000000"), field_ids=("pat",)
    )
    facts[fact_key("price_band_lower")] = Fact(
        status="conflict", numeric=Decimal("320"), field_ids=("a", "b")
    )
    results = _index(run_engine(facts))
    roce = results[("roce", "FY2024")]
    assert roce.exception_status == "blocked"
    assert roce.result is None
    assert "missing input" in (roce.reason or "")
    assert "ebit" in (roce.reason or "")
    # PAT is unverified. RoNW reads it and does not read the conflicting price.
    ronw = results[("ronw", "FY2024")]
    assert ronw.exception_status == "blocked"
    assert ronw.result is None
    assert "unverified" in (ronw.reason or "")
    pe = results[("pe_lower", "FY2024")]
    assert pe.exception_status == "blocked"
    assert pe.result is None
    assert "conflict" in (pe.reason or "")
    mcap = results[("post_issue_mcap_lower", "post-issue")]
    assert mcap.exception_status == "blocked"
    assert mcap.result is None
    assert "conflict" in (mcap.reason or "")
    # A blocked price does not stop a formula that does not use it.
    assert results[("ebitda_margin", "FY2023")].result == Decimal("17.500000")


def test_zero_and_negative_denominators_are_not_guessed():
    facts = {
        fact_key("revenue", "FY2024"): _num("0", "rev"),
        fact_key("ebitda", "FY2024"): _num("10", "ebitda"),
        fact_key("pat", "FY2024"): _num("-5", "pat"),
        fact_key("pat", "FY2023"): _num("4", "pat-2"),
        fact_key("pat", "FY2022"): _num("-1", "pat-3"),
    }
    results = _index(run_engine(facts))
    margin = results[("ebitda_margin", "FY2024")]
    assert margin.exception_status == "division_by_zero"
    assert margin.result is None
    cagr = results[("pat_cagr_3y", "FY2022-FY2024")]
    assert cagr.exception_status == "blocked"
    assert cagr.result is None
    assert "not positive" in (cagr.reason or "")


def test_non_consecutive_years_do_not_invent_a_cagr():
    facts = {
        fact_key("revenue", "FY2020"): _num("100", "a"),
        fact_key("revenue", "FY2021"): _num("110", "b"),
        fact_key("revenue", "FY2024"): _num("200", "c"),
    }
    results = _index(run_engine(facts))
    cagr = results[("revenue_cagr_3y", "3y")]
    assert cagr.exception_status == "non_comparable_period"
    assert cagr.result is None
