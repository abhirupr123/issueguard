"""Every formula, checked against a value computed by hand.

The expected numbers are literals. They are not produced by calling the
function under test a second time.
"""

from decimal import Decimal

from ipolens import formulas


def test_post_issue_shares_adds_the_fresh_issue_only():
    # 50,000,000 + 25,000,000 = 75,000,000. An offer for sale is not an input.
    assert formulas.post_issue_shares(Decimal("50000000"), Decimal("25000000")) == Decimal("75000000.000000")


def test_market_cap_at_both_ends_of_the_band():
    shares = Decimal("75000000")
    # 320 * 75,000,000 = 24,000,000,000
    assert formulas.market_cap(Decimal("320"), shares) == Decimal("24000000000.000000")
    # 337 * 75,000,000 = 25,275,000,000
    assert formulas.market_cap(Decimal("337"), shares) == Decimal("25275000000.000000")


def test_price_to_earnings_uses_post_issue_shares():
    # EPS = 600,000,000 / 75,000,000 = 8. P/E = 320 / 8 = 40, and 337 / 8 = 42.125.
    pat = Decimal("600000000")
    shares = Decimal("75000000")
    assert formulas.price_to_earnings(Decimal("320"), pat, shares) == Decimal("40.000000")
    assert formulas.price_to_earnings(Decimal("337"), pat, shares) == Decimal("42.125000")


def test_ev_to_ebitda_subtracts_cash_and_adds_borrowings():
    # EV = 24,000,000,000 + 500,000,000 - 200,000,000 = 24,300,000,000
    # EV/EBITDA = 24,300,000,000 / 1,000,000,000 = 24.3
    assert formulas.enterprise_value(
        Decimal("24000000000"), Decimal("500000000"), Decimal("200000000")
    ) == Decimal("24300000000.000000")
    assert formulas.ev_to_ebitda(
        Decimal("24000000000"), Decimal("500000000"), Decimal("200000000"), Decimal("1000000000")
    ) == Decimal("24.300000")
    # Upper EV = 25,275,000,000 + 500,000,000 - 200,000,000 = 25,575,000,000 / 1,000,000,000 = 25.575
    assert formulas.ev_to_ebitda(
        Decimal("25275000000"), Decimal("500000000"), Decimal("200000000"), Decimal("1000000000")
    ) == Decimal("25.575000")


def test_price_to_book():
    # 24,000,000,000 / 2,500,000,000 = 9.6
    assert formulas.price_to_book(Decimal("24000000000"), Decimal("2500000000")) == Decimal("9.600000")
    # 25,275,000,000 / 2,500,000,000 = 10.11
    assert formulas.price_to_book(Decimal("25275000000"), Decimal("2500000000")) == Decimal("10.110000")


def test_return_on_net_worth():
    # 600,000,000 / 2,500,000,000 * 100 = 24
    assert formulas.return_on_net_worth(Decimal("600000000"), Decimal("2500000000")) == Decimal("24.000000")


def test_return_on_capital_employed_uses_ebit_not_ebitda():
    # 80 / (250 + 50) * 100 = 26.6666... -> 26.666667
    assert formulas.return_on_capital_employed(Decimal("80"), Decimal("250"), Decimal("50")) == Decimal(
        "26.666667"
    )


def test_debt_to_equity():
    # 500 / 2,500 = 0.2
    assert formulas.debt_to_equity(Decimal("500"), Decimal("2500")) == Decimal("0.200000")


def test_margins():
    # 100 / 500 * 100 = 20. 60 / 500 * 100 = 12.
    assert formulas.margin(Decimal("100"), Decimal("500")) == Decimal("20.000000")
    assert formulas.margin(Decimal("60"), Decimal("500")) == Decimal("12.000000")
    # 50 / 320 * 100 = 15.625. 25 / 320 * 100 = 7.8125.
    assert formulas.margin(Decimal("50"), Decimal("320")) == Decimal("15.625000")
    assert formulas.margin(Decimal("25"), Decimal("320")) == Decimal("7.812500")


def test_three_year_cagr_uses_two_intervals():
    # (500 / 320) ** (1/2) - 1 = 0.25 exactly, so 25 percent.
    assert formulas.cagr(Decimal("500"), Decimal("320"), 2) == Decimal("25.000000")
    # (60 / 25) ** (1/2) - 1 = 0.549193338... -> 54.919334 percent.
    assert formulas.cagr(Decimal("60"), Decimal("25"), 2) == Decimal("54.919334")


def test_free_float_promoter_dilution_and_fresh_issue_share():
    # 35,000,000 / 75,000,000 * 100 = 46.6666... -> 46.666667
    assert formulas.free_float_percent(Decimal("35000000"), Decimal("75000000")) == Decimal("46.666667")
    # Printed holdings, not a recomputed share count: 80.00 - 53.33 = 26.67
    assert formulas.promoter_dilution(Decimal("80.00"), Decimal("53.33")) == Decimal("26.670000")
    # 800 / 1,200 * 100 = 66.6666... -> 66.666667
    assert formulas.fresh_issue_share(Decimal("800"), Decimal("1200")) == Decimal("66.666667")


def test_peer_median_and_premium():
    # Even count: (25 + 30) / 2 = 27.5. (14 + 16) / 2 = 15. (3.5 + 4) / 2 = 3.75.
    assert formulas.median([Decimal("30"), Decimal("25")]) == Decimal("27.500000")
    assert formulas.median([Decimal("14"), Decimal("16")]) == Decimal("15.000000")
    assert formulas.median([Decimal("3.5"), Decimal("4")]) == Decimal("3.750000")
    # Odd count: the middle value, not an average with a neighbour.
    assert formulas.median([Decimal("10"), Decimal("30"), Decimal("20")]) == Decimal("20.000000")
    # 40 / 27.5 - 1 = 0.454545... -> 45.454545 percent.
    assert formulas.premium_to_median(Decimal("40"), Decimal("27.5")) == Decimal("45.454545")
    # 42.125 / 27.5 - 1 = 0.53181818... -> 53.181818 percent.
    assert formulas.premium_to_median(Decimal("42.125"), Decimal("27.5")) == Decimal("53.181818")


def test_formula_modules_do_not_call_a_model():
    from pathlib import Path

    import ipolens.engine as engine
    import ipolens.formulas as formulas_module

    assert "llm" not in Path(formulas_module.__file__).read_text().lower()
    assert "ipolens.llm" not in Path(engine.__file__).read_text()
