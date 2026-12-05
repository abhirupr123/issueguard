"""Stable domain vocabulary for the IPO working pipeline.

Policy rules are data in a policy pack, not constants named after an
institution. The sample pack lives next to this module. Nothing here evaluates it.
"""

DOCUMENT_TYPES: tuple[str, ...] = (
    "rhp",
    "exchange_snapshot",
    "issuer_filing",
    "anchor",
    "policy",
    "public_snapshot",
    "exposure_summary",
    "template",
    "prior_note",
    "other",
)

# Previous notes are format references, not factual evidence. Templates are
# blank forms. "other" stays out of the fact base until someone classifies it.
NON_EVIDENCE_TYPES: frozenset[str] = frozenset({"template", "prior_note", "other"})

# Changeable market inputs must carry the time the snapshot was taken.
TIMESTAMP_REQUIRED_TYPES: frozenset[str] = frozenset({"exchange_snapshot", "public_snapshot"})

# Lower rank wins when two evidence documents disagree. Frozen onto the row
# at ingest so a later change to this table does not rewrite history.
# Order: RHP, official exchange, issuer or lead-manager filing, anchor filing,
# investment policy, then public snapshots, then previous notes. The exposure
# summary is an internal limit input, not an issuer fact, so it sits with the
# policy rather than ahead of the RHP.
SOURCE_RANK: dict[str, int] = {
    "rhp": 1,
    "exchange_snapshot": 2,
    "issuer_filing": 3,
    "anchor": 4,
    "policy": 5,
    "exposure_summary": 6,
    "public_snapshot": 7,
    "prior_note": 8,
    "template": 9,
    "other": 10,
}

CONFIDENTIALITY_LEVELS: tuple[str, ...] = ("public", "internal", "confidential", "restricted")

ISSUE_TYPES: tuple[str, ...] = ("mainboard", "sme")

ROLES: tuple[str, ...] = ("admin", "analyst", "reviewer", "approver")

JOB_KINDS: tuple[str, ...] = (
    "parse_document",
    "extract_fields",
    "calculate",
    "evaluate_policy",
    "render_outputs",
)

# evaluate_policy and render_outputs stay in the check constraint and fail closed
# until those workers exist. Extraction and calculation are implemented.
IMPLEMENTED_JOB_KINDS: frozenset[str] = frozenset({"parse_document", "extract_fields", "calculate"})

# Offer documents and market snapshots can carry cited issuer facts.
# A policy pack, a template, a prior note, and an unclassified file cannot.
EXTRACTABLE_DOCUMENT_TYPES: frozenset[str] = frozenset(
    {
        "rhp",
        "exchange_snapshot",
        "issuer_filing",
        "anchor",
        "public_snapshot",
    }
)
