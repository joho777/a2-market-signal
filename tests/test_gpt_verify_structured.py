"""Tests for structured-fact auto-verification in gpt_verify.

Regression coverage for the extraction bug where deterministic numeric facts
(FRED API, Freddie Mac PMMS CSV) were spuriously rejected by the prose-based
LLM verifier — letting civic-calendar noise dominate the verified pool while
current market metrics (rates, inventory, DOM) were dropped.

Contract:
- A fact with is_structured=True must be auto-verified WITHOUT calling the LLM.
- A fact with is_structured falsey must still go through openai_chat().
"""
from unittest import mock

from app.extractors import gpt_verify


def test_structured_fact_auto_verified_without_llm():
    fact = {
        "id": 131,
        "metric_name": "mortgage_rate_30yr_fixed",
        "metric_value": 6.53,
        "observation_date": "2026-05-28",
        "source_url": "https://www.freddiemac.com/pmms/docs/PMMS_history.csv",
        "source_quote": "6.53% (PMMS week of 2026-05-28)",
        "is_structured": True,
        "model_name": "pmms-csv",
        "metadata": {},
    }

    with mock.patch.object(gpt_verify, "openai_chat") as mock_chat, \
         mock.patch.object(gpt_verify, "insert_verification") as mock_insert:
        result = gpt_verify.process_fact(fact)

    assert result is True
    mock_chat.assert_not_called()  # the whole point: no LLM round-trip
    mock_insert.assert_called_once()
    kwargs = mock_insert.call_args.kwargs
    assert kwargs["fact_id"] == 131
    assert kwargs["verified"] is True
    assert kwargs["verifier_model"].startswith("structured:")
    assert kwargs["metadata"]["auto_verified_structured"] is True
    assert kwargs["metadata"]["publication_risk"] == "low"


def test_unstructured_fact_still_calls_llm():
    fact = {
        "id": 500,
        "metric_name": "meeting_time",
        "metric_value": 19,
        "observation_date": "2026-06-01",
        "source_url": "https://a2gov.legistar.com/Calendar.aspx",
        "source_quote": "Council convenes at 7:00 PM on June 1.",
        "is_structured": False,
        "model_name": "gpt-5.5",
        "raw_text": "The Ann Arbor City Council convenes at 7:00 PM on June 1.",
        "metadata": {},
    }

    fake_response = {
        "model": "gpt-5.5",
        "content": (
            '{"verified": true, "publication_risk": "low", "warnings": [], '
            '"reason": "supported", "rejection_basis": "none"}'
        ),
    }
    with mock.patch.object(gpt_verify, "openai_chat", return_value=fake_response) as mock_chat, \
         mock.patch.object(gpt_verify, "insert_verification") as mock_insert:
        result = gpt_verify.process_fact(fact)

    assert result is True
    mock_chat.assert_called_once()  # prose fact must still be LLM-verified
    mock_insert.assert_called_once()
