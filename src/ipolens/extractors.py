"""Deterministic extractors. Regex for labelled lines, a table parser for rows.

A model is not asked for a field these two already found, except repeating
narrative fields, which the regex does not own. Every candidate carries the
offsets of its quote into the page text. The caller runs the citation check
before the row is treated as verified.
"""

import re
from dataclasses import dataclass
from decimal import Decimal

from ipolens.citations import locate_quote
from ipolens.field_schema import SPECS_BY_NAME
from ipolens.money import parse_number, quantize, to_inr

_NUMBER = r"([0-9,]+(?:\.[0-9]+)?)"
_SCALE = r"(crore|lakh|thousand)"
_MONEY = rf"{_NUMBER}\s+{_SCALE}"
_FY_ROW = re.compile(
    rf"^(FY\d{{4}})\s*\|\s*{_MONEY}\s*\|\s*{_MONEY}\s*\|\s*{_MONEY}\s*\|\s*{_MONEY}"
    rf"\s*\|\s*{_MONEY}\s*\|\s*{_MONEY}\s*\|\s*{_MONEY}\s*\|\s*{_NUMBER}\s*$"
)
_PEER_ROW = re.compile(rf"^([^|]+?)\s*\|\s*{_NUMBER}\s*\|\s*{_NUMBER}\s*\|\s*{_NUMBER}\s*$")

_FINANCIAL_HEADER = (
    "Financial year | Revenue | EBITDA | EBIT | PAT | Net worth | Borrowings | Cash | Shares outstanding"
)
_PEER_HEADER = "Peer | P/E | EV/EBITDA | P/B"
_FINANCIAL_COLUMNS = (
    ("revenue", 2),
    ("ebitda", 4),
    ("ebit", 6),
    ("pat", 8),
    ("net_worth", 10),
    ("total_borrowings", 12),
    ("cash", 14),
)

_LINE_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "price_band",
        re.compile(rf"Price band:\s*INR\s*{_NUMBER}\s*to\s*INR\s*{_NUMBER}\s*per share"),
        "pair",
    ),
    ("lot_size", re.compile(rf"Lot size:\s*{_NUMBER}\s*shares"), "count"),
    ("issue_size", re.compile(rf"Issue size:\s*INR\s*{_MONEY}\b"), "money"),
    ("fresh_issue", re.compile(rf"Fresh issue:\s*INR\s*{_MONEY}\b"), "money"),
    ("offer_for_sale", re.compile(rf"Offer for sale:\s*INR\s*{_MONEY}\b"), "money"),
    ("issue_open_date", re.compile(r"Issue opens:\s*(\d{4}-\d{2}-\d{2})"), "date"),
    ("issue_close_date", re.compile(r"Issue closes:\s*(\d{4}-\d{2}-\d{2})"), "date"),
    ("listing_exchanges", re.compile(r"Listing exchanges:\s*(.+)"), "text"),
    ("pre_issue_shares", re.compile(rf"Pre-issue shares outstanding:\s*{_NUMBER}"), "shares"),
    ("fresh_issue_shares", re.compile(rf"Fresh issue shares:\s*{_NUMBER}"), "shares"),
    ("promoter_pre_issue_shares", re.compile(rf"Promoter pre-issue shares:\s*{_NUMBER}"), "shares"),
    ("promoter_post_issue_shares", re.compile(rf"Promoter post-issue shares:\s*{_NUMBER}"), "shares"),
    ("promoter_pre_issue_pct", re.compile(rf"Promoter pre-issue holding:\s*{_NUMBER}%"), "percent"),
    ("promoter_post_issue_pct", re.compile(rf"Promoter post-issue holding:\s*{_NUMBER}%"), "percent"),
    ("post_issue_public_shares", re.compile(rf"Post-issue public shares:\s*{_NUMBER}"), "shares"),
    ("objects_of_the_issue", re.compile(r"Objects of the issue:\s*(.+)"), "text"),
    ("credit_rating", re.compile(r"Credit rating:\s*(.+)"), "text"),
)


@dataclass(frozen=True, slots=True)
class PageText:
    page_number: int
    text: str


@dataclass(frozen=True, slots=True)
class Candidate:
    field_name: str
    period: str | None
    entity_label: str | None
    value_text: str | None
    value_numeric: Decimal | None
    canonical_unit: str
    stated_scale: str
    page_number: int
    span_start: int | None
    span_end: int | None
    quote: str
    method: str
    confidence: Decimal
    llm_provider: str | None = None


@dataclass(frozen=True, slots=True)
class LlmProposal:
    field_name: str
    period: str | None
    entity_label: str | None
    value_text: str | None
    raw_number: str | None
    scale: str | None
    page_number: int
    quote: str
    confidence: Decimal


def iter_lines(text: str) -> list[tuple[int, int, str]]:
    lines: list[tuple[int, int, str]] = []
    offset = 0
    for line in text.split("\n"):
        lines.append((offset, offset + len(line), line))
        offset += len(line) + 1
    return lines


def extract_regex(pages: list[PageText]) -> list[Candidate]:
    found: list[Candidate] = []
    for page in pages:
        for line_start, _line_end, line in iter_lines(page.text):
            for name, pattern, kind in _LINE_RULES:
                match = pattern.search(line)
                if match is None:
                    continue
                quote = line[match.start() : match.end()]
                start = line_start + match.start()
                end = line_start + match.end()
                if name == "price_band":
                    found.append(
                        _numeric_candidate(
                            "price_band_lower",
                            None,
                            None,
                            match.group(1),
                            "unit",
                            "INR",
                            page.page_number,
                            start,
                            end,
                            quote,
                            "regex",
                        )
                    )
                    found.append(
                        _numeric_candidate(
                            "price_band_upper",
                            None,
                            None,
                            match.group(2),
                            "unit",
                            "INR",
                            page.page_number,
                            start,
                            end,
                            quote,
                            "regex",
                        )
                    )
                    continue
                if kind == "money":
                    found.append(
                        _numeric_candidate(
                            name,
                            None,
                            None,
                            match.group(1),
                            match.group(2),
                            "INR",
                            page.page_number,
                            start,
                            end,
                            quote,
                            "regex",
                        )
                    )
                elif kind == "shares":
                    found.append(
                        _numeric_candidate(
                            name,
                            None,
                            None,
                            match.group(1),
                            "shares",
                            "shares",
                            page.page_number,
                            start,
                            end,
                            quote,
                            "regex",
                        )
                    )
                elif kind == "count":
                    found.append(
                        _numeric_candidate(
                            name,
                            None,
                            None,
                            match.group(1),
                            "unit",
                            "count",
                            page.page_number,
                            start,
                            end,
                            quote,
                            "regex",
                        )
                    )
                elif kind == "percent":
                    found.append(
                        _numeric_candidate(
                            name,
                            None,
                            None,
                            match.group(1),
                            "percent",
                            "percent",
                            page.page_number,
                            start,
                            end,
                            quote,
                            "regex",
                        )
                    )
                elif kind == "date":
                    found.append(
                        _text_candidate(
                            name,
                            None,
                            None,
                            match.group(1),
                            "date",
                            page.page_number,
                            start,
                            end,
                            quote,
                            "regex",
                        )
                    )
                else:
                    found.append(
                        _text_candidate(
                            name,
                            None,
                            None,
                            match.group(1).strip(),
                            "text",
                            page.page_number,
                            start,
                            end,
                            quote,
                            "regex",
                        )
                    )
    return found


def extract_tables(pages: list[PageText]) -> list[Candidate]:
    found: list[Candidate] = []
    for page in pages:
        lines = iter_lines(page.text)
        financial = False
        peers = False
        for line_start, _line_end, line in lines:
            stripped = line.strip()
            if stripped == _FINANCIAL_HEADER:
                financial = True
                peers = False
                continue
            if stripped == _PEER_HEADER:
                peers = True
                financial = False
                continue
            if financial:
                match = _FY_ROW.match(line)
                if match is None:
                    financial = False
                    continue
                found.extend(_financial_row(page.page_number, line_start, line, match))
            elif peers:
                match = _PEER_ROW.match(line)
                if match is None:
                    peers = False
                    continue
                found.extend(_peer_row(page.page_number, line_start, line, match))
    return found


def candidates_from_proposals(
    pages: list[PageText], proposals: list[LlmProposal]
) -> tuple[list[Candidate], int]:
    """Turn model proposals into candidates. A quote that is not on the page stays unverified."""
    by_number = {page.page_number: page for page in pages}
    accepted: list[Candidate] = []
    rejected = 0
    for proposal in proposals:
        spec = SPECS_BY_NAME.get(proposal.field_name)
        page = by_number.get(proposal.page_number)
        if spec is None or page is None or not proposal.quote:
            rejected += 1
            continue
        located = locate_quote(page.text, proposal.quote)
        start, end = located if located is not None else (None, None)
        if (
            spec.kind == "money"
            and proposal.raw_number
            and proposal.scale in {"crore", "lakh", "thousand", "unit"}
        ):
            accepted.append(
                _numeric_candidate(
                    proposal.field_name,
                    proposal.period,
                    proposal.entity_label,
                    proposal.raw_number,
                    proposal.scale or "unit",
                    "INR",
                    proposal.page_number,
                    start,
                    end,
                    proposal.quote,
                    "llm",
                    proposal.confidence,
                    "pending",
                )
            )
        elif spec.kind in {"shares", "count", "percent", "ratio"} and proposal.raw_number:
            unit = {"shares": "shares", "count": "count", "percent": "percent", "ratio": "ratio"}[spec.kind]
            scale = "percent" if spec.kind == "percent" else ("shares" if spec.kind == "shares" else "ratio")
            if spec.kind == "count":
                scale = "unit"
            accepted.append(
                _numeric_candidate(
                    proposal.field_name,
                    proposal.period,
                    proposal.entity_label,
                    proposal.raw_number,
                    scale,
                    unit,
                    proposal.page_number,
                    start,
                    end,
                    proposal.quote,
                    "llm",
                    proposal.confidence,
                    "pending",
                )
            )
        else:
            label = proposal.entity_label
            if spec.repeating and not label:
                label = proposal.quote[:200]
            accepted.append(
                Candidate(
                    field_name=proposal.field_name,
                    period=proposal.period,
                    entity_label=label,
                    value_text=proposal.value_text if proposal.value_text is not None else proposal.quote,
                    value_numeric=None,
                    canonical_unit="text" if spec.kind in {"text", "rating", "date"} else spec.kind,
                    stated_scale="text" if spec.kind in {"text", "rating"} else spec.kind,
                    page_number=proposal.page_number,
                    span_start=start,
                    span_end=end,
                    quote=proposal.quote,
                    method="llm",
                    confidence=proposal.confidence,
                    llm_provider="pending",
                )
            )
    return accepted, rejected


def _financial_row(page_number: int, line_start: int, line: str, match: re.Match[str]) -> list[Candidate]:
    period = match.group(1)
    found: list[Candidate] = []
    for name, group in _FINANCIAL_COLUMNS:
        amount = match.group(group)
        scale = match.group(group + 1)
        phrase = line[match.start(group) : match.end(group + 1)]
        start = line_start + match.start(group)
        end = line_start + match.end(group + 1)
        found.append(
            _numeric_candidate(
                name,
                period,
                None,
                amount,
                scale,
                "INR",
                page_number,
                start,
                end,
                phrase,
                "table",
            )
        )
    share_group = 16
    phrase = line[match.start(share_group) : match.end(share_group)]
    found.append(
        _numeric_candidate(
            "shares_outstanding",
            period,
            None,
            match.group(share_group),
            "shares",
            "shares",
            page_number,
            line_start + match.start(share_group),
            line_start + match.end(share_group),
            phrase,
            "table",
        )
    )
    return found


def _peer_row(page_number: int, line_start: int, line: str, match: re.Match[str]) -> list[Candidate]:
    label = match.group(1).strip()
    if label.lower() == "peer":
        return []
    columns = (("peer_pe", 2), ("peer_ev_ebitda", 3), ("peer_pb", 4))
    found: list[Candidate] = []
    for name, group in columns:
        phrase = line[match.start(group) : match.end(group)]
        found.append(
            _numeric_candidate(
                name,
                None,
                label,
                match.group(group),
                "ratio",
                "ratio",
                page_number,
                line_start + match.start(group),
                line_start + match.end(group),
                phrase,
                "table",
            )
        )
    return found


def _numeric_candidate(
    name: str,
    period: str | None,
    entity_label: str | None,
    raw: str,
    scale: str,
    unit: str,
    page_number: int,
    start: int | None,
    end: int | None,
    quote: str,
    method: str,
    confidence: Decimal | None = None,
    llm_provider: str | None = None,
) -> Candidate:
    amount = parse_number(raw)
    if unit == "INR":
        numeric = to_inr(amount, scale if scale in {"crore", "lakh", "thousand", "unit"} else "unit")
        shown = f"{raw} {scale}".strip() if scale not in {"unit", "shares", "ratio", "percent"} else raw
    elif unit == "percent":
        numeric = quantize(amount)
        shown = f"{raw}%"
    else:
        numeric = quantize(amount)
        shown = raw
    return Candidate(
        field_name=name,
        period=period,
        entity_label=entity_label,
        value_text=shown,
        value_numeric=numeric,
        canonical_unit=unit,
        stated_scale=scale,
        page_number=page_number,
        span_start=start,
        span_end=end,
        quote=quote,
        method=method,
        confidence=confidence if confidence is not None else Decimal("1.0000"),
        llm_provider=llm_provider,
    )


def _text_candidate(
    name: str,
    period: str | None,
    entity_label: str | None,
    value: str,
    scale: str,
    page_number: int,
    start: int,
    end: int,
    quote: str,
    method: str,
) -> Candidate:
    unit = "date" if scale == "date" else "text"
    return Candidate(
        field_name=name,
        period=period,
        entity_label=entity_label,
        value_text=value,
        value_numeric=None,
        canonical_unit=unit,
        stated_scale=scale,
        page_number=page_number,
        span_start=start,
        span_end=end,
        quote=quote,
        method=method,
        confidence=Decimal("1.0000"),
    )
