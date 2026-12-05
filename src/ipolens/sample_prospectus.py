"""Synthetic offer-document text. Generated into a PDF by tests and by the demo command.

This is not a filing. The numbers are chosen so the formulas have exact
hand checks. Nothing here is copied from a real prospectus.
"""

LONG_RHP_PAGES = 554

_FILLER = (
    "General corporate information continues on this page. "
    "No term of the offering is stated here. "
    "The narrative is intentionally uneventful.\n"
)


def _financial_table() -> str:
    return "\n".join(
        [
            (
                "Financial year | Revenue | EBITDA | EBIT | PAT | Net worth | "
                "Borrowings | Cash | Shares outstanding"
            ),
            (
                "FY2024 | 500.00 crore | 100.00 crore | 80.00 crore | 60.00 crore | "
                "250.00 crore | 50.00 crore | 20.00 crore | 50,000,000"
            ),
            (
                "FY2023 | 400.00 crore | 70.00 crore | 55.00 crore | 40.00 crore | "
                "200.00 crore | 60.00 crore | 15.00 crore | 48,000,000"
            ),
            (
                "FY2022 | 320.00 crore | 50.00 crore | 40.00 crore | 25.00 crore | "
                "160.00 crore | 70.00 crore | 10.00 crore | 48,000,000"
            ),
        ]
    )


def rhp_pages() -> list[str]:
    issue = "\n".join(
        [
            "Northwind Sensors Limited",
            "Price band: INR 320 to INR 337 per share",
            "Lot size: 44 shares",
            "Issue size: INR 1,200.00 crore",
            "Fresh issue: INR 800.00 crore",
            "Offer for sale: INR 400.00 crore",
            "Issue opens: 2026-11-03",
            "Issue closes: 2026-11-05",
            "Listing exchanges: NSE, BSE",
            "Pre-issue shares outstanding: 50,000,000",
            "Fresh issue shares: 25,000,000",
            "Promoter pre-issue shares: 40,000,000",
            "Promoter post-issue shares: 40,000,000",
            "Promoter pre-issue holding: 80.00%",
            "Promoter post-issue holding: 53.33%",
            "Post-issue public shares: 35,000,000",
            "Objects of the issue: The fresh issue proceeds will fund the manufacturing expansion.",
        ]
    )
    financials = _financial_table()
    peers = "\n".join(
        [
            "Peer | P/E | EV/EBITDA | P/B",
            "Alpha | 25.00 | 14.00 | 3.50",
            "Beta | 30.00 | 16.00 | 4.00",
            "Credit rating: BBB+ stable",
            "Key risk factors: Customer concentration could reduce revenue.",
        ]
    )
    return [issue, financials, peers]


def long_rhp_pages(count: int = LONG_RHP_PAGES) -> list[str]:
    """A prospectus long enough that one model call cannot hold it.

    The facts sit under the headings an analyst would use. Credit rating is
    omitted on purpose, so that field stays missing while the job still finishes.
    """
    if count < 500:
        raise ValueError("a long prospectus has at least 500 pages")
    pages = [_FILLER * 2 for _ in range(count)]
    pages[0] = "\n".join(
        [
            "Contents",
            "Offer Document Summary .......... 2",
            "Capital Structure .......... 8",
            "Objects of the Issue .......... 12",
            "Basis for Issue Price .......... 20",
            "Restated Financial Information .......... 40",
            "Risk Factors .......... 500",
        ]
    )
    pages[1] = "\n".join(
        [
            "Offer Document Summary",
            "Northwind Sensors Limited",
            "Price band: INR 320 to INR 337 per share",
            "Lot size: 44 shares",
            "Issue size: INR 1,200.00 crore",
            "Fresh issue: INR 800.00 crore",
            "Offer for sale: INR 400.00 crore",
            "Issue opens: 2026-11-03",
            "Issue closes: 2026-11-05",
            "Listing exchanges: NSE, BSE",
        ]
    )
    pages[7] = "\n".join(
        [
            "Capital Structure",
            "Pre-issue shares outstanding: 50,000,000",
            "Fresh issue shares: 25,000,000",
            "Promoter pre-issue shares: 40,000,000",
            "Promoter post-issue shares: 40,000,000",
            "Promoter pre-issue holding: 80.00%",
            "Promoter post-issue holding: 53.33%",
            "Post-issue public shares: 35,000,000",
        ]
    )
    pages[11] = "\n".join(
        [
            "Objects of the Issue",
            "Objects of the issue: The fresh issue proceeds will fund the manufacturing expansion.",
        ]
    )
    pages[19] = "\n".join(
        [
            "Basis for Issue Price",
            "Peer | P/E | EV/EBITDA | P/B",
            "Alpha | 25.00 | 14.00 | 3.50",
            "Beta | 30.00 | 16.00 | 4.00",
        ]
    )
    pages[39] = "Restated Financial Information\n" + _financial_table()
    pages[499] = "\n".join(
        [
            "Risk Factors",
            "Key risk factors: Customer concentration could reduce revenue.",
        ]
    )
    return pages


def conflicting_price_page() -> str:
    """Same upper price, a different lower price, and the same lot size."""
    return "\n".join(
        [
            "Northwind Sensors Limited",
            "Price band: INR 300 to INR 337 per share",
            "Lot size: 44 shares",
        ]
    )
