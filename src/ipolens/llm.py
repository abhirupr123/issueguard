"""Model providers propose a value, a page, and a verbatim quote. They do not calculate.

`fake` never opens a socket. Tests and CI use it. `none` skips the model and
leaves narrative fields missing. `bedrock` and `gemini` are called only when
that provider is selected, and a missing credential fails that call before any
request is sent. A proposal that does not include a quote is dropped here.
The citation check, which lives with the page text, is what accepts the rest.

The caller decides which pages to send. This module does not reject a long
prospectus. A window that comes back as something other than JSON raises
PermanentJobError; the router skips that window and keeps going.
"""

import json
from decimal import Decimal
from typing import Protocol

from ipolens.errors import PermanentJobError
from ipolens.extractors import LlmProposal, PageText
from ipolens.field_schema import FieldSpec

_RISK_MARKER = "Key risk factors: "


class LlmProvider(Protocol):
    name: str

    def propose(self, pages: list[PageText], missing: list[FieldSpec]) -> list[LlmProposal]: ...


class LlmTransport(Protocol):
    def complete(self, prompt: str) -> str: ...


class FakeLlmProvider:
    """Copy the key-risk sentence off the stored page. No other field, no network."""

    name = "fake"

    def propose(self, pages: list[PageText], missing: list[FieldSpec]) -> list[LlmProposal]:
        if not any(spec.name == "key_risk_factor" for spec in missing):
            return []
        proposals: list[LlmProposal] = []
        for page in pages:
            start = 0
            while True:
                index = page.text.find(_RISK_MARKER, start)
                if index < 0:
                    break
                rest = index + len(_RISK_MARKER)
                newline = page.text.find("\n", rest)
                if newline < 0:
                    newline = len(page.text)
                quote = page.text[rest:newline]
                start = newline + 1
                if not quote.strip():
                    continue
                proposals.append(
                    LlmProposal(
                        field_name="key_risk_factor",
                        period=None,
                        entity_label=None,
                        value_text=quote,
                        raw_number=None,
                        scale=None,
                        page_number=page.page_number,
                        quote=quote,
                        confidence=Decimal("0.7500"),
                    )
                )
        return proposals


class StaticTransport:
    """Test double. Returns a prepared string and records the prompt."""

    def __init__(self, response: str) -> None:
        self.response = response
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.response


class PromptLlmProvider:
    """A provider that only parses a transport response. The transport does the I/O."""

    def __init__(self, name: str, transport: LlmTransport) -> None:
        self.name = name
        self._transport = transport

    def propose(self, pages: list[PageText], missing: list[FieldSpec]) -> list[LlmProposal]:
        if not missing:
            return []
        raw = self._transport.complete(build_prompt(pages, missing))
        return parse_proposals(raw)


class BotoBedrockTransport:
    """Anthropic messages on Amazon Bedrock. Other model families need their own transport."""

    def __init__(self, region: str, model_id: str) -> None:
        self.region = region
        self.model_id = model_id

    def complete(self, prompt: str) -> str:
        if not self.model_id:
            raise PermanentJobError("BEDROCK_MODEL_ID is not set")
        import boto3

        client = boto3.client("bedrock-runtime", region_name=self.region)
        body = json.dumps(
            {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 4000,
                "messages": [{"role": "user", "content": prompt}],
            }
        )
        response = client.invoke_model(modelId=self.model_id, body=body)
        payload = json.loads(response["body"].read())
        return str(payload["content"][0]["text"])


class GeminiTransport:
    def __init__(self, model: str, api_key: str) -> None:
        self.model = model
        self.api_key = api_key

    def complete(self, prompt: str) -> str:
        if not self.api_key:
            raise PermanentJobError("GEMINI_API_KEY is not set")
        import urllib.request

        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent?key={self.api_key}"
        )
        data = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
        request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
                payload = json.loads(response.read().decode())
        except Exception:
            # The request URL carries the key. Do not attach the underlying error.
            raise PermanentJobError("gemini request failed") from None
        return str(payload["candidates"][0]["content"]["parts"][0]["text"])


def build_prompt(pages: list[PageText], missing: list[FieldSpec]) -> str:
    fields = "\n".join(f"- {spec.name}: {spec.description}" for spec in missing)
    chunks = [f"--- page {page.page_number} ---\n{page.text}" for page in pages]
    return (
        "Extract only the listed fields. Reply with a JSON array. Each item has "
        "field_name, page_number, quote, value_text, raw_number, scale, confidence. "
        "quote must be copied verbatim from that page. Do not calculate, and omit any "
        "field you cannot quote.\n\n"
        f"Fields:\n{fields}\n\n" + "\n\n".join(chunks)
    )


def parse_proposals(raw: str) -> list[LlmProposal]:
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PermanentJobError("model response was not JSON") from exc
    if isinstance(payload, dict):
        payload = payload.get("proposals", [])
    if not isinstance(payload, list):
        raise PermanentJobError("model response was not a list of proposals")
    proposals: list[LlmProposal] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        quote = item.get("quote")
        field_name = item.get("field_name")
        page_number = item.get("page_number")
        if not isinstance(quote, str) or not quote.strip():
            continue
        if not isinstance(field_name, str) or not field_name:
            continue
        if not isinstance(page_number, int):
            continue
        raw_number = item.get("raw_number")
        scale = item.get("scale")
        value_text = item.get("value_text")
        confidence = _confidence(item.get("confidence"))
        proposals.append(
            LlmProposal(
                field_name=field_name,
                period=item.get("period") if isinstance(item.get("period"), str) else None,
                entity_label=item.get("entity_label") if isinstance(item.get("entity_label"), str) else None,
                value_text=value_text if isinstance(value_text, str) else None,
                raw_number=str(raw_number)
                if isinstance(raw_number, str | int | float) and raw_number != ""
                else None,
                scale=scale if isinstance(scale, str) else None,
                page_number=page_number,
                quote=quote,
                confidence=confidence,
            )
        )
    return proposals


def _confidence(value: object) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except Exception:
        return Decimal("0.5000")
    if parsed < 0 or parsed > 1:
        return Decimal("0.5000")
    return parsed.quantize(Decimal("0.0001"))


def build_llm(
    provider: str, *, bedrock_region: str, bedrock_model_id: str, gemini_model: str, gemini_api_key: str
) -> LlmProvider | None:
    if provider == "none":
        return None
    if provider == "fake":
        return FakeLlmProvider()
    if provider == "bedrock":
        return PromptLlmProvider("bedrock", BotoBedrockTransport(bedrock_region, bedrock_model_id))
    if provider == "gemini":
        return PromptLlmProvider("gemini", GeminiTransport(gemini_model, gemini_api_key))
    raise PermanentJobError(f"unknown LLM_PROVIDER: {provider}")
