"""Versioned field list for one IPO note.

`ipo-note-1` is the schema this code writes. A later schema is a new version,
not an edit of these names, so rows already stored keep their meaning.
Extraction is idempotent per document checksum and this version.
"""

from dataclasses import dataclass
from decimal import Decimal

SCHEMA_VERSION = "ipo-note-1"

# Two money figures agree when the relative gap is at most 0.1 percent.
# Percents agree within 0.01 percentage points. Share counts and lot sizes
# have to match exactly: a one-share gap is a different fact, not rounding.
MONEY_RELATIVE_TOLERANCE = Decimal("0.001")
PERCENT_ABSOLUTE_TOLERANCE = Decimal("0.01")
RATIO_ABSOLUTE_TOLERANCE = Decimal("0.0001")

NUMERIC_KINDS = frozenset({"money", "shares", "count", "percent", "ratio"})
FINANCIAL_FIELDS = frozenset(
    {
        "revenue",
        "ebitda",
        "ebit",
        "pat",
        "net_worth",
        "total_borrowings",
        "cash",
        "shares_outstanding",
    }
)


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    kind: str
    description: str
    repeating: bool = False


FIELD_SPECS: tuple[FieldSpec, ...] = (
    FieldSpec("price_band_lower", "money", "Lower end of the price band, per share."),
    FieldSpec("price_band_upper", "money", "Upper end of the price band, per share."),
    FieldSpec("lot_size", "count", "Minimum application lot, in shares."),
    FieldSpec("issue_size", "money", "Total issue size, fresh issue plus offer for sale."),
    FieldSpec("fresh_issue", "money", "Fresh issue amount."),
    FieldSpec("offer_for_sale", "money", "Offer for sale amount."),
    FieldSpec("issue_open_date", "date", "Issue opening date."),
    FieldSpec("issue_close_date", "date", "Issue closing date."),
    FieldSpec("listing_exchanges", "text", "Exchanges where the issue proposes to list."),
    FieldSpec("pre_issue_shares", "shares", "Shares outstanding before the issue."),
    FieldSpec("fresh_issue_shares", "shares", "Shares the fresh issue adds. Not derived from the amount."),
    FieldSpec("promoter_pre_issue_shares", "shares", "Promoter shares before the issue."),
    FieldSpec("promoter_post_issue_shares", "shares", "Promoter shares after the issue."),
    FieldSpec("promoter_pre_issue_pct", "percent", "Promoter holding before the issue, as printed."),
    FieldSpec("promoter_post_issue_pct", "percent", "Promoter holding after the issue, as printed."),
    FieldSpec("post_issue_public_shares", "shares", "Post-issue shares held by the public."),
    FieldSpec("objects_of_the_issue", "text", "Stated objects of the issue."),
    FieldSpec("revenue", "money", "Restated revenue for one financial year."),
    FieldSpec("ebitda", "money", "Restated EBITDA for one financial year."),
    FieldSpec("ebit", "money", "Restated EBIT for one financial year. EBITDA is not a substitute."),
    FieldSpec("pat", "money", "Restated profit after tax for one financial year."),
    FieldSpec("net_worth", "money", "Restated net worth for one financial year."),
    FieldSpec("total_borrowings", "money", "Restated total borrowings for one financial year."),
    FieldSpec("cash", "money", "Restated cash for one financial year."),
    FieldSpec("shares_outstanding", "shares", "Shares outstanding in the restated financials."),
    FieldSpec("credit_rating", "rating", "Credit rating, when the document states one."),
    FieldSpec("peer_pe", "ratio", "Peer price to earnings.", repeating=True),
    FieldSpec("peer_ev_ebitda", "ratio", "Peer enterprise value to EBITDA.", repeating=True),
    FieldSpec("peer_pb", "ratio", "Peer price to book.", repeating=True),
    FieldSpec("key_risk_factor", "text", "A key risk factor quoted from the document.", repeating=True),
)

SPECS_BY_NAME: dict[str, FieldSpec] = {spec.name: spec for spec in FIELD_SPECS}


def fact_key(name: str, period: str | None = None, entity_label: str | None = None) -> str:
    return f"{name}|{period or ''}|{entity_label or ''}"


def split_fact_key(key: str) -> tuple[str, str, str]:
    name, period, entity = key.split("|", 2)
    return name, period, entity


def display_fact_key(key: str) -> str:
    name, period, entity = split_fact_key(key)
    label = name
    if period:
        label = f"{label}:{period}"
    if entity:
        label = f"{label}:{entity}"
    return label


def values_agree(kind: str, left: Decimal, right: Decimal) -> bool:
    gap = abs(left - right)
    if kind == "money":
        base = max(abs(left), abs(right), Decimal("1"))
        return gap / base <= MONEY_RELATIVE_TOLERANCE
    if kind == "percent":
        return gap <= PERCENT_ABSOLUTE_TOLERANCE
    if kind == "ratio":
        return gap <= RATIO_ABSOLUTE_TOLERANCE
    return gap == 0


def texts_agree(left: str, right: str) -> bool:
    return left.strip() == right.strip()
