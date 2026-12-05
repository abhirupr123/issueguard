from decimal import Decimal

from ipolens.citations import citation_matches
from ipolens.extractors import PageText, extract_regex, extract_tables
from ipolens.field_schema import SCHEMA_VERSION, values_agree
from ipolens.llm import FakeLlmProvider, build_prompt, parse_proposals
from ipolens.sample_prospectus import rhp_pages


def _pages() -> list[PageText]:
    return [PageText(number, text) for number, text in enumerate(rhp_pages(), start=1)]


def _by_name(rows, name, period=None, label=None):
    found = [
        row for row in rows if row.field_name == name and row.period == period and row.entity_label == label
    ]
    assert len(found) == 1, name
    return found[0]


def test_regex_and_table_read_the_synthetic_prospectus_and_cite_it():
    pages = _pages()
    rows = extract_regex(pages) + extract_tables(pages)
    by_page = {page.page_number: page.text for page in pages}
    for row in rows:
        assert citation_matches(by_page[row.page_number], row.span_start, row.span_end, row.quote)
        assert row.method in {"regex", "table"}
    price = _by_name(rows, "price_band_lower")
    assert price.value_numeric == Decimal("320.000000")
    assert price.stated_scale == "unit"
    assert _by_name(rows, "issue_size").value_numeric == Decimal("12000000000.000000")
    assert _by_name(rows, "issue_size").stated_scale == "crore"
    assert _by_name(rows, "fresh_issue_shares").value_numeric == Decimal("25000000.000000")
    assert _by_name(rows, "promoter_post_issue_pct").value_numeric == Decimal("53.330000")
    assert _by_name(rows, "issue_open_date").value_text == "2026-11-03"
    assert _by_name(rows, "credit_rating").value_text == "BBB+ stable"
    revenue = _by_name(rows, "revenue", "FY2024")
    assert revenue.method == "table"
    assert revenue.value_numeric == Decimal("5000000000.000000")
    assert _by_name(rows, "peer_pe", label="Alpha").value_numeric == Decimal("25.000000")
    assert _by_name(rows, "peer_pb", label="Beta").value_numeric == Decimal("4.000000")
    assert SCHEMA_VERSION == "ipo-note-1"


def test_values_inside_tolerance_agree_and_outside_do_not():
    assert values_agree("money", Decimal("320"), Decimal("320.20")) is True
    assert values_agree("money", Decimal("320"), Decimal("300")) is False
    assert values_agree("percent", Decimal("53.33"), Decimal("53.335")) is True
    assert values_agree("percent", Decimal("53.33"), Decimal("53.35")) is False
    assert values_agree("shares", Decimal("44"), Decimal("44")) is True
    assert values_agree("shares", Decimal("44"), Decimal("45")) is False


def test_fake_provider_quotes_the_risk_and_drops_a_bare_number():
    pages = _pages()
    proposals = FakeLlmProvider().propose(pages, [type("S", (), {"name": "key_risk_factor"})()])
    assert len(proposals) == 1
    assert proposals[0].quote == "Customer concentration could reduce revenue."
    assert proposals[0].page_number == 3
    assert "Customer concentration could reduce revenue." in pages[2].text
    parsed = parse_proposals(
        '[{"field_name": "lot_size", "page_number": 1, "raw_number": "44", "scale": "unit"},'
        ' {"field_name": "lot_size", "page_number": 1, "quote": "Lot size: 44 shares", "raw_number": "44"}]'
    )
    assert len(parsed) == 1
    assert parsed[0].quote == "Lot size: 44 shares"
    prompt = build_prompt(pages[:1], [])
    assert "verbatim" in prompt
    assert "Do not calculate" in prompt
