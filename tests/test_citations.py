from decimal import Decimal

from ipolens.citations import citation_matches, locate_quote
from ipolens.extraction import judgment
from ipolens.extractors import Candidate


def test_citation_requires_the_quote_at_those_offsets():
    page = "Price band: INR 320 to INR 337 per share"
    quote = "INR 320"
    start = page.index(quote)
    end = start + len(quote)
    assert citation_matches(page, start, end, quote) is True
    assert citation_matches(page, start + 1, end, quote) is False
    assert citation_matches(page, start, end, "INR 300") is False
    assert citation_matches(page, -1, end, quote) is False
    assert citation_matches(page, start, len(page) + 1, quote) is False
    assert citation_matches(page, None, end, quote) is False
    assert locate_quote(page, quote) == (start, end)
    assert locate_quote(page, "not on the page") is None


def test_a_bad_offset_is_unverified_even_when_the_number_parsed():
    page = "Price band: INR 320 to INR 337 per share"
    candidate = Candidate(
        field_name="price_band_lower",
        period=None,
        entity_label=None,
        value_text="320",
        value_numeric=Decimal("320.000000"),
        canonical_unit="INR",
        stated_scale="unit",
        page_number=1,
        span_start=0,
        span_end=3,
        quote="INR 320",
        method="llm",
        confidence=Decimal("0.9000"),
        llm_provider="fake",
    )
    assert judgment(page, candidate) == "unverified"
    start, end = locate_quote(page, "INR 320")
    accepted = Candidate(
        field_name="price_band_lower",
        period=None,
        entity_label=None,
        value_text="320",
        value_numeric=Decimal("320.000000"),
        canonical_unit="INR",
        stated_scale="unit",
        page_number=1,
        span_start=start,
        span_end=end,
        quote="INR 320",
        method="regex",
        confidence=Decimal("1.0000"),
    )
    assert judgment(page, accepted) == "valid"


def test_money_scales_convert_to_rupees():
    from ipolens.money import parse_number, to_inr

    assert to_inr(parse_number("1,200.00"), "crore") == Decimal("12000000000.000000")
    assert to_inr(parse_number("1.5"), "lakh") == Decimal("150000.000000")
    assert to_inr(parse_number("10"), "thousand") == Decimal("10000.000000")
    assert to_inr(parse_number("320"), "unit") == Decimal("320.000000")
