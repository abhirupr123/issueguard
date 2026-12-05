"""Policy packs are data. This module loads them. It does not evaluate them.

The bundled file is the sample institutional policy. A row in `policy_packs`
stores the same document as JSON when a team keeps a copy in the database.
Thresholds live in the document, not in the rule id.
"""

import json
from dataclasses import dataclass
from pathlib import Path

_PACK_PATH = Path(__file__).resolve().parent / "policies" / "sample_institutional.json"


@dataclass(frozen=True, slots=True)
class PolicyRuleDef:
    id: str
    title: str
    description: str
    metric: str
    comparator: str
    threshold: str
    unit: str
    outlook: str | None = None


@dataclass(frozen=True, slots=True)
class PolicyPackDef:
    code: str
    name: str
    version: str
    description: str
    rules: tuple[PolicyRuleDef, ...]

    def as_document(self) -> dict[str, object]:
        return (
            json.loads(_PACK_PATH.read_text())
            if self.code == "sample_institutional"
            else {
                "code": self.code,
                "name": self.name,
                "version": self.version,
                "description": self.description,
                "rules": [rule.__dict__ for rule in self.rules],
            }
        )


def load_sample_policy() -> PolicyPackDef:
    payload = json.loads(_PACK_PATH.read_text())
    return pack_from_document(payload)


def pack_from_document(payload: dict[str, object]) -> PolicyPackDef:
    rules_raw = payload.get("rules")
    if not isinstance(rules_raw, list) or not rules_raw:
        raise ValueError("policy pack has no rules")
    rules: list[PolicyRuleDef] = []
    seen: set[str] = set()
    for item in rules_raw:
        if not isinstance(item, dict):
            raise ValueError("policy rule must be an object")
        rule_id = str(item.get("id") or "")
        threshold = str(item.get("threshold") or "")
        if not rule_id or not threshold:
            raise ValueError("policy rule needs an id and a threshold")
        if rule_id in seen:
            raise ValueError(f"duplicate policy rule id: {rule_id}")
        seen.add(rule_id)
        outlook = item.get("outlook")
        rules.append(
            PolicyRuleDef(
                id=rule_id,
                title=str(item.get("title") or ""),
                description=str(item.get("description") or ""),
                metric=str(item.get("metric") or ""),
                comparator=str(item.get("comparator") or ""),
                threshold=threshold,
                unit=str(item.get("unit") or ""),
                outlook=str(outlook) if isinstance(outlook, str) else None,
            )
        )
    return PolicyPackDef(
        code=str(payload.get("code") or ""),
        name=str(payload.get("name") or ""),
        version=str(payload.get("version") or ""),
        description=str(payload.get("description") or ""),
        rules=tuple(rules),
    )
