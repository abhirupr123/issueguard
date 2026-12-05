"""Choose which pages a model is allowed to see.

Regex and table extractors read every page. A model does not. Each field
group is routed to the prospectus section that usually contains it, headings
first and the table of contents only when no heading was found, then to pages
that score on the group's keywords. Those pages are packed into contiguous
windows that stay under a token budget. Page numbers on the window are the
stored page numbers, so a quote still cites the real page.

A field with no candidate page is not sent. The caller marks it missing.
Nothing here fails the job because the prospectus is long.
"""

import re
from dataclasses import dataclass

from ipolens.errors import PermanentJobError
from ipolens.extractors import LlmProposal, PageText
from ipolens.field_schema import FIELD_SPECS, FieldSpec
from ipolens.llm import build_prompt

# Printed offer documents use these headings. Matching is case-insensitive.
SECTION_TITLES: tuple[str, ...] = (
    "Restated Financial Information",
    "Capital Structure",
    "Objects of the Issue",
    "Basis for Issue Price",
    "Risk Factors",
    "Offer Document Summary",
)

_CHARS_PER_TOKEN = 4
_TITLE_ALT = "|".join(re.escape(title) for title in sorted(SECTION_TITLES, key=len, reverse=True))
_HEADING = re.compile(
    rf"^(?:section\s+[0-9ivxlc]+\s*[-–—.:]*\s*)?(?P<title>{_TITLE_ALT})\s*$",
    re.IGNORECASE,
)
_TOC_ENTRY = re.compile(
    rf"^(?P<title>{_TITLE_ALT})(?:\s*\.{{2,}}\s*|\s+)(?P<page>\d+)\s*$",
    re.IGNORECASE,
)
_CANONICAL = {title.lower(): title for title in SECTION_TITLES}
_CONFIG_ERRORS = ("BEDROCK_MODEL_ID", "GEMINI_API_KEY", "unknown LLM_PROVIDER")


@dataclass(frozen=True, slots=True)
class FieldGroup:
    name: str
    field_names: tuple[str, ...]
    sections: tuple[str, ...]
    keywords: tuple[str, ...]


FIELD_GROUPS: tuple[FieldGroup, ...] = (
    FieldGroup(
        "offer_terms",
        (
            "price_band_lower",
            "price_band_upper",
            "lot_size",
            "issue_size",
            "fresh_issue",
            "offer_for_sale",
            "issue_open_date",
            "issue_close_date",
            "listing_exchanges",
        ),
        ("Offer Document Summary", "Basis for Issue Price"),
        (
            "price band",
            "lot size",
            "issue size",
            "fresh issue",
            "offer for sale",
            "issue opens",
            "issue closes",
            "listing exchange",
        ),
    ),
    FieldGroup(
        "capital_structure",
        (
            "pre_issue_shares",
            "fresh_issue_shares",
            "promoter_pre_issue_shares",
            "promoter_post_issue_shares",
            "promoter_pre_issue_pct",
            "promoter_post_issue_pct",
            "post_issue_public_shares",
        ),
        ("Capital Structure",),
        ("pre-issue shares", "promoter", "public shares", "shareholding", "capital structure"),
    ),
    FieldGroup(
        "objects",
        ("objects_of_the_issue",),
        ("Objects of the Issue",),
        ("objects of the issue", "proceeds"),
    ),
    FieldGroup(
        "financials",
        (
            "revenue",
            "ebitda",
            "ebit",
            "pat",
            "net_worth",
            "total_borrowings",
            "cash",
            "shares_outstanding",
        ),
        ("Restated Financial Information",),
        ("restated financial", "revenue", "ebitda", "profit after tax", "net worth", "borrowings"),
    ),
    FieldGroup(
        "rating",
        ("credit_rating",),
        ("Offer Document Summary", "Basis for Issue Price"),
        ("credit rating",),
    ),
    FieldGroup(
        "peers",
        ("peer_pe", "peer_ev_ebitda", "peer_pb"),
        ("Basis for Issue Price",),
        ("peer", "p/e", "ev/ebitda", "p/b"),
    ),
    FieldGroup(
        "risks",
        ("key_risk_factor",),
        ("Risk Factors",),
        ("risk factor", "key risk"),
    ),
)


@dataclass(frozen=True, slots=True)
class SectionSpan:
    title: str
    start_page: int
    end_page: int
    source: str


def estimate_tokens(text: str) -> int:
    """Rough token count. Four characters is one token, and an empty string is zero."""
    if not text:
        return 0
    return (len(text) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN


def detect_sections(pages: list[PageText]) -> list[SectionSpan]:
    """Headings set the start page. A contents line is used only if no heading exists."""
    if not pages:
        return []
    last_page = max(page.page_number for page in pages)
    headings: dict[str, int] = {}
    contents: dict[str, int] = {}
    for page in pages:
        for line in page.text.split("\n"):
            stripped = re.sub(r"\s+", " ", line).strip()
            if not stripped:
                continue
            heading = _HEADING.match(stripped)
            if heading is not None:
                title = _CANONICAL[heading.group("title").lower()]
                headings.setdefault(title, page.page_number)
                continue
            entry = _TOC_ENTRY.match(stripped)
            if entry is None:
                continue
            title = _CANONICAL[entry.group("title").lower()]
            number = int(entry.group("page"))
            if 1 <= number <= last_page:
                contents.setdefault(title, number)
    starts = dict(contents)
    starts.update(headings)
    ordered = sorted(set(starts.values()))
    spans: list[SectionSpan] = []
    for title, start in sorted(starts.items(), key=lambda item: (item[1], item[0])):
        later = [page for page in ordered if page > start]
        end = (later[0] - 1) if later else last_page
        source = "heading" if title in headings else "toc"
        spans.append(SectionSpan(title, start, end, source))
    return spans


def keyword_score(text: str, keywords: tuple[str, ...]) -> int:
    lowered = text.lower()
    return sum(lowered.count(keyword.lower()) for keyword in keywords)


def select_pages(pages: list[PageText], group: FieldGroup, spans: list[SectionSpan]) -> list[PageText]:
    """Section pages, plus an outside page only when its keywords outscore the section."""
    by_number = {page.page_number: page for page in pages}
    chosen: dict[int, PageText] = {}
    section_pages: list[PageText] = []
    titles = set(group.sections)
    for span in spans:
        if span.title not in titles:
            continue
        for number in range(span.start_page, span.end_page + 1):
            page = by_number.get(number)
            if page is None or number in chosen:
                continue
            chosen[number] = page
            section_pages.append(page)
    best = max((keyword_score(page.text, group.keywords) for page in section_pages), default=0)
    for page in pages:
        score = keyword_score(page.text, group.keywords)
        if score <= 0:
            continue
        if section_pages and score <= best:
            continue
        chosen[page.page_number] = page
    return [chosen[number] for number in sorted(chosen)]


def pack_windows(pages: list[PageText], specs: list[FieldSpec], token_budget: int) -> list[list[PageText]]:
    """Contiguous runs, each prompt at or under the token budget. Same page number on a slice."""
    if not pages or token_budget <= 0 or not specs:
        return []
    if estimate_tokens(build_prompt([], specs)) >= token_budget:
        return []
    pieces: list[PageText] = []
    for page in pages:
        pieces.extend(_slices(page, _max_chars(specs, token_budget, page.page_number)))
    windows: list[list[PageText]] = []
    current: list[PageText] = []
    pending = pieces
    while pending:
        piece = pending.pop(0)
        if current and piece.page_number not in {current[-1].page_number, current[-1].page_number + 1}:
            windows.append(current)
            current = []
        trial = [*current, piece]
        if not current or estimate_tokens(build_prompt(trial, specs)) <= token_budget:
            current = trial
            continue
        windows.append(current)
        if estimate_tokens(build_prompt([piece], specs)) <= token_budget:
            current = [piece]
            continue
        shrunk = _shrink(piece, specs, token_budget)
        if shrunk is None:
            current = []
            continue
        rest = piece.text[len(shrunk.text) :]
        if rest.strip():
            pending.insert(0, PageText(piece.page_number, rest))
        current = [shrunk]
    if current:
        windows.append(current)
    return windows


def collect_proposals(
    provider: object,
    pages: list[PageText],
    missing: list[FieldSpec],
    token_budget: int,
) -> tuple[list[LlmProposal], int]:
    """One model call per window. A bad window is skipped. A missing credential still raises."""
    spans = detect_sections(pages)
    proposals: list[LlmProposal] = []
    skipped = 0
    propose = getattr(provider, "propose")
    for group, specs in _groups_for(missing):
        selected = select_pages(pages, group, spans)
        for window in pack_windows(selected, specs, token_budget):
            try:
                batch = propose(window, specs)
            except PermanentJobError as exc:
                if any(marker in str(exc) for marker in _CONFIG_ERRORS):
                    raise
                skipped += 1
                continue
            proposals.extend(batch)
    return _dedupe(proposals), skipped


def _groups_for(missing: list[FieldSpec]) -> list[tuple[FieldGroup, list[FieldSpec]]]:
    by_name = {spec.name: spec for spec in missing}
    grouped: list[tuple[FieldGroup, list[FieldSpec]]] = []
    claimed: set[str] = set()
    for group in FIELD_GROUPS:
        specs = [by_name[name] for name in group.field_names if name in by_name]
        if specs:
            grouped.append((group, specs))
            claimed.update(spec.name for spec in specs)
    leftover = [spec for spec in missing if spec.name not in claimed]
    if leftover:
        keywords = tuple(spec.name.replace("_", " ") for spec in leftover)
        group = FieldGroup("other", tuple(spec.name for spec in leftover), (), keywords)
        grouped.append((group, leftover))
    return grouped


def _max_chars(specs: list[FieldSpec], token_budget: int, page_number: int) -> int:
    """How many characters of one page fit under the budget, leaving the prompt header."""
    base = estimate_tokens(build_prompt([PageText(page_number, "")], specs))
    room = token_budget - base
    if room <= 1:
        return 0
    return (room - 1) * _CHARS_PER_TOKEN


def _slices(page: PageText, max_chars: int) -> list[PageText]:
    if max_chars <= 0:
        return []
    if len(page.text) <= max_chars:
        return [page]
    slices: list[PageText] = []
    start = 0
    text = page.text
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            break_at = text.rfind("\n", start + 1, end)
            if break_at > start:
                end = break_at
        chunk = text[start:end]
        if not chunk:
            break
        slices.append(PageText(page.page_number, chunk))
        start = end
    return slices or [page]


def _shrink(page: PageText, specs: list[FieldSpec], token_budget: int) -> PageText | None:
    text = page.text
    while text and estimate_tokens(build_prompt([PageText(page.page_number, text)], specs)) > token_budget:
        text = text[: max(len(text) // 2, 1)]
        if len(text) <= 1:
            return None
        newline = text.rfind("\n")
        if newline > 0:
            text = text[:newline]
    if not text:
        return None
    return PageText(page.page_number, text)


def _dedupe(proposals: list[LlmProposal]) -> list[LlmProposal]:
    seen: set[tuple[str, str | None, str | None, int, str]] = set()
    unique: list[LlmProposal] = []
    for proposal in proposals:
        key = (
            proposal.field_name,
            proposal.period,
            proposal.entity_label,
            proposal.page_number,
            proposal.quote,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(proposal)
    return unique


def grouped_field_names() -> list[str]:
    names = [name for group in FIELD_GROUPS for name in group.field_names]
    known = {spec.name for spec in FIELD_SPECS}
    if set(names) != known or len(names) != len(known):
        missing = sorted(known.symmetric_difference(names))
        raise RuntimeError(f"field groups do not match the schema: {missing}")
    return names
