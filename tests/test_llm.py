import pytest

from ipolens.errors import PermanentJobError
from ipolens.extractors import PageText
from ipolens.field_schema import SPECS_BY_NAME
from ipolens.llm import PromptLlmProvider, StaticTransport, build_llm


def test_a_model_response_without_a_quote_is_dropped():
    transport = StaticTransport(
        '[{"field_name": "credit_rating", "page_number": 1, "value_text": "BBB+"},'
        ' {"field_name": "credit_rating", "page_number": 1, "quote": "BBB+ stable"}]'
    )
    provider = PromptLlmProvider("bedrock", transport)
    proposals = provider.propose(
        [PageText(1, "Credit rating: BBB+ stable")],
        [SPECS_BY_NAME["credit_rating"]],
    )
    assert [item.quote for item in proposals] == ["BBB+ stable"]
    assert "Do not calculate" in transport.prompts[0]
    assert "verbatim" in transport.prompts[0]


def test_providers_are_selected_without_a_network_call():
    assert (
        build_llm(
            "none",
            bedrock_region="us-east-1",
            bedrock_model_id="",
            gemini_model="gemini-2.0-flash",
            gemini_api_key="",
        )
        is None
    )
    fake = build_llm(
        "fake",
        bedrock_region="us-east-1",
        bedrock_model_id="",
        gemini_model="gemini-2.0-flash",
        gemini_api_key="",
    )
    assert fake is not None and fake.name == "fake"
    bedrock = build_llm(
        "bedrock",
        bedrock_region="us-east-1",
        bedrock_model_id="",
        gemini_model="gemini-2.0-flash",
        gemini_api_key="",
    )
    assert bedrock is not None
    with pytest.raises(PermanentJobError, match="BEDROCK_MODEL_ID"):
        bedrock.propose([PageText(1, "hello")], [SPECS_BY_NAME["credit_rating"]])


def test_gemini_without_a_key_fails_before_any_request():
    provider = build_llm(
        "gemini",
        bedrock_region="us-east-1",
        bedrock_model_id="unused",
        gemini_model="gemini-2.0-flash",
        gemini_api_key="",
    )
    assert provider is not None
    with pytest.raises(PermanentJobError, match="GEMINI_API_KEY") as raised:
        provider.propose([PageText(1, "hello")], [SPECS_BY_NAME["credit_rating"]])
    message = str(raised.value)
    assert "http" not in message.lower()
    assert "key=" not in message.lower()
