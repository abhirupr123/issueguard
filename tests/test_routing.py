"""Section routing keeps a long prospectus inside a per-call token budget."""

from decimal import Decimal

from ipolens.errors import PermanentJobError
from ipolens.extractors import LlmProposal, PageText, extract_regex, extract_tables
from ipolens.field_schema import FIELD_SPECS, SPECS_BY_NAME
from ipolens.llm import build_llm, build_prompt
from ipolens.routing import (
    FIELD_GROUPS,
    collect_proposals,
    detect_sections,
    estimate_tokens,
    grouped_field_names,
    pack_windows,
    select_pages,
)
from ipolens.sample_prospectus import long_rhp_pages


def _pages(count: int | None = None) -> list[PageText]:
    source = long_rhp_pages() if count is None else long_rhp_pages(count)
    return [PageText(number, text) for number, text in enumerate(source, start=1)]


def _group(name: str):
    return next(group for group in FIELD_GROUPS if group.name == name)


def test_every_schema_field_is_in_one_group():
    assert grouped_field_names()
    names = [name for group in FIELD_GROUPS for name in group.field_names]
    assert sorted(names) == sorted(spec.name for spec in FIELD_SPECS)


def test_heading_wins_over_a_wrong_contents_page():
    pages = [
        PageText(1, "Risk Factors .......... 2\nOffer Document Summary .......... 3"),
        PageText(2, "This page is not the risk section."),
        PageText(3, "Offer terms would be printed in this section."),
        PageText(4, "Risk Factors\nKey risk factors: A customer could leave."),
    ]
    spans = {span.title: span for span in detect_sections(pages)}
    assert spans["Risk Factors"].start_page == 4
    assert spans["Risk Factors"].source == "heading"
    assert spans["Offer Document Summary"].start_page == 3
    assert spans["Offer Document Summary"].source == "toc"


def test_deterministic_extractors_read_every_page_with_no_size_limit():
    pages = _pages()
    assert len(pages) >= 500
    assert sum(len(page.text) for page in pages) > 80_000
    found = extract_regex(pages) + extract_tables(pages)
    price = next(item for item in found if item.field_name == "price_band_lower")
    revenue = next(item for item in found if item.field_name == "revenue" and item.period == "FY2024")
    shares = next(item for item in found if item.field_name == "pre_issue_shares")
    assert price.page_number == 2
    assert revenue.page_number == 40
    assert shares.page_number == 8
    assert "credit_rating" not in {item.field_name for item in found}


def test_risk_windows_stay_on_the_risk_pages_and_under_the_budget():
    pages = _pages()
    spans = detect_sections(pages)
    selected = select_pages(pages, _group("risks"), spans)
    assert selected
    assert min(page.page_number for page in selected) >= 500
    assert all(page.page_number != 2 for page in selected)
    specs = [SPECS_BY_NAME["key_risk_factor"]]
    windows = pack_windows(selected, specs, token_budget=8000)
    assert windows
    for window in windows:
        assert estimate_tokens(build_prompt(window, specs)) <= 8000
        assert all(page.page_number >= 500 for page in window)


def test_a_tiny_budget_splits_one_page_without_dropping_the_page_number():
    page = PageText(12, "\n".join(f"risk factor number {index} stays on this page" for index in range(40)))
    specs = [SPECS_BY_NAME["key_risk_factor"]]
    budget = estimate_tokens(build_prompt([], specs)) + 30
    windows = pack_windows([page], specs, token_budget=budget)
    assert len(windows) > 1
    for window in windows:
        assert estimate_tokens(build_prompt(window, specs)) <= budget
        assert {item.page_number for item in window} == {12}
    covered = "".join(item.text for window in windows for item in window)
    assert "risk factor number 0" in covered
    assert "risk factor number 39" in covered


def test_keyword_scoring_finds_a_page_when_no_heading_exists():
    pages = [
        PageText(1, "General corporate information continues on this page."),
        PageText(7, "The key risk factor is customer concentration."),
    ]
    selected = select_pages(pages, _group("risks"), detect_sections(pages))
    assert [page.page_number for page in selected] == [7]


def test_a_bad_model_window_is_skipped_and_a_missing_credential_still_raises():
    pages = _pages()
    specs = [SPECS_BY_NAME["key_risk_factor"]]

    class Boom:
        def propose(self, pages: list[PageText], missing: list) -> list[LlmProposal]:
            del pages, missing
            raise PermanentJobError("model response was not JSON")

    proposals, skipped = collect_proposals(Boom(), pages, specs, token_budget=8000)
    assert proposals == []
    assert skipped >= 1

    class OneQuote:
        def propose(self, window: list[PageText], missing: list) -> list[LlmProposal]:
            del missing
            return [
                LlmProposal(
                    field_name="key_risk_factor",
                    period=None,
                    entity_label=None,
                    value_text="customer concentration",
                    raw_number=None,
                    scale=None,
                    page_number=window[0].page_number,
                    quote="customer concentration",
                    confidence=Decimal("0.7500"),
                )
            ]

    proposals, skipped = collect_proposals(OneQuote(), pages, specs, token_budget=200)
    assert skipped == 0
    assert len(proposals) >= 2
    assert {item.page_number for item in proposals} >= {500}

    provider = build_llm(
        "bedrock",
        bedrock_region="us-east-1",
        bedrock_model_id="",
        gemini_model="gemini-2.0-flash",
        gemini_api_key="",
    )
    try:
        collect_proposals(provider, pages[:1], specs, token_budget=8000)
    except PermanentJobError as exc:
        assert "BEDROCK_MODEL_ID" in str(exc)
    else:
        raise AssertionError("a missing credential must still fail")
