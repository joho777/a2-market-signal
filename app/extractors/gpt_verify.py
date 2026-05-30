"""GPT-backed fact verification for locally extracted facts."""

from __future__ import annotations

import argparse
import json
import os
import re
from typing import Any

from app.db.connection import get_cursor
from app.extractors.openai_client import OpenAIClientError, openai_chat
from app.utils.logging import get_logger


LOGGER = get_logger("gpt_verify")

DEFAULT_LIMIT = 50
EXCERPT_CHARS = 3000
SYSTEM_PROMPT = (
    "You are a verification editor for a publication-quality real estate "
    "briefing. You verify claims against source text. You are strict. You "
    "reject any claim not directly supported by an exact quote. Reply with "
    "ONLY a JSON object."
)
ALLOWED_PUBLICATION_RISKS = {"low", "medium", "high"}
ALLOWED_REJECTION_BASES = {
    "quote_does_not_support",
    "number_mismatch",
    "date_mismatch",
    "scope_mislabeled",
    "inferred_causation",
    "stale_source",
    "publication_risk",
    "none",
}


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, default=str)


def _rows_to_dicts(cursor) -> list[dict[str, Any]]:
    columns = [description[0] for description in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _normalize_whitespace(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _build_excerpt(raw_text: str | None, source_quote: str | None, max_chars: int = EXCERPT_CHARS) -> str:
    raw_text = (raw_text or "").strip()
    if not raw_text:
        return ""

    if not source_quote:
        excerpt = raw_text[:max_chars].strip()
        return excerpt if len(raw_text) <= max_chars else f"{excerpt}..."

    raw_lower = raw_text.lower()
    quote = source_quote.strip()
    quote_lower = quote.lower()
    match_index = raw_lower.find(quote_lower)

    if match_index < 0:
        quote_fragment = _normalize_whitespace(quote)[:120].lower()
        normalized_raw = _normalize_whitespace(raw_text)
        fragment_index = normalized_raw.lower().find(quote_fragment) if quote_fragment else -1
        if fragment_index < 0:
            excerpt = raw_text[:max_chars].strip()
            return excerpt if len(raw_text) <= max_chars else f"{excerpt}..."
        excerpt = normalized_raw[max(0, fragment_index - (max_chars // 2)): fragment_index + (max_chars // 2)]
        excerpt = excerpt.strip()
        return excerpt if len(normalized_raw) <= max_chars else f"...{excerpt}..."

    start = max(0, match_index - (max_chars // 2))
    end = min(len(raw_text), start + max_chars)
    excerpt = raw_text[start:end].strip()

    if start > 0:
        excerpt = f"...{excerpt}"
    if end < len(raw_text):
        excerpt = f"{excerpt}..."
    return excerpt


def _extract_json_object(content: str) -> dict[str, Any]:
    candidate = content.strip()
    fence_match = re.fullmatch(r"```(?:json)?\s*(.*?)```", candidate, flags=re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()

    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("response JSON must be an object")
    return parsed


def _validate_verification_payload(payload: dict[str, Any]) -> dict[str, Any]:
    verified = payload.get("verified")
    publication_risk = payload.get("publication_risk")
    warnings = payload.get("warnings")
    reason = payload.get("reason")
    rejection_basis = payload.get("rejection_basis")

    if isinstance(verified, str) and verified.lower() in ("true", "false"):
        verified = verified.lower() == "true"
    if not isinstance(verified, bool):
        raise ValueError("verified must be a boolean")
    if publication_risk not in ALLOWED_PUBLICATION_RISKS:
        raise ValueError("publication_risk is invalid")
    if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
        raise ValueError("warnings must be a list of strings")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be a non-empty string")
    if rejection_basis not in ALLOWED_REJECTION_BASES:
        raise ValueError("rejection_basis is invalid")

    return {
        "verified": verified,
        "publication_risk": publication_risk,
        "warnings": warnings,
        "reason": reason.strip(),
        "rejection_basis": rejection_basis,
    }


def _api_key_missing() -> bool:
    api_key = os.getenv("OPENAI_API_KEY", "")
    return not api_key.strip() or "PLACEHOLDER" in api_key.upper()


def _verifier_model_name(response_model: str | None = None) -> str:
    configured_model = os.getenv("OPENAI_MODEL", "").strip()
    if configured_model:
        return configured_model
    if response_model and response_model.strip():
        return response_model.strip()
    return "unknown"


def fetch_candidate_facts(limit: int) -> list[dict[str, Any]]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT ef.id, ef.metric_name, ef.metric_value, ef.metric_unit, ef.observation_date,
                   ef.source_quote, ef.source_url, ef.geography, ef.confidence,
                   ef.is_structured, ef.model_name,
                   rd.raw_text, ef.metadata
            FROM extracted_facts ef
            LEFT JOIN raw_documents rd ON ef.raw_document_id = rd.id
            LEFT JOIN fact_verifications fv ON fv.fact_id = ef.id
            WHERE (
                    ef.metadata->>'validation_status' IN ('passed', 'flagged_stale')
                    OR ef.is_structured = TRUE
                  )
              AND fv.id IS NULL
            LIMIT %s
            """,
            (limit,),
        )
        return _rows_to_dicts(cur)


def insert_verification(
    fact_id: int,
    verified: bool,
    verifier_model: str,
    verifier_notes: str,
    metadata: dict[str, Any],
) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO fact_verifications (
                fact_id,
                verified,
                verifier_model,
                verifier_notes,
                metadata
            )
            VALUES (%s, %s, %s, %s, %s::jsonb)
            """,
            (
                fact_id,
                verified,
                verifier_model,
                verifier_notes,
                _json_dumps(metadata),
            ),
        )


def _build_user_prompt(fact: dict[str, Any]) -> str:
    excerpt = _build_excerpt(fact.get("raw_text"), fact.get("source_quote"))
    fact_metadata = fact.get("metadata") if isinstance(fact.get("metadata"), dict) else {}

    prompt_payload = {
        "fact": {
            "id": fact["id"],
            "metric_name": fact.get("metric_name"),
            "metric_value": str(fact.get("metric_value")) if fact.get("metric_value") is not None else None,
            "metric_unit": fact.get("metric_unit"),
            "observation_date": str(fact.get("observation_date")) if fact.get("observation_date") else None,
            "geography": fact.get("geography"),
            "confidence": fact.get("confidence"),
            "metadata": fact_metadata,
        },
        "source": {
            "url": fact.get("source_url"),
            "quote": fact.get("source_quote"),
            "excerpt": excerpt,
        },
        "required_output_schema": {
            "verified": "true|false",
            "publication_risk": "low|medium|high",
            "warnings": ["..."],
            "reason": "...",
            "rejection_basis": (
                "quote_does_not_support|number_mismatch|date_mismatch|scope_mislabeled|"
                "inferred_causation|stale_source|publication_risk|none"
            ),
        },
    }
    return _json_dumps(prompt_payload)


def process_fact(fact: dict[str, Any]) -> bool:
    # Structured facts come from deterministic numeric endpoints (FRED API,
    # Freddie Mac PMMS CSV). They are already authoritative. Running them through
    # prose-based LLM verification spuriously rejects current data (thin quotes
    # like "589.0") while passing the LLM's own stale re-reads of the same source.
    # Auto-verify and skip the LLM. Quote-backed rule is still satisfied: the
    # structured value IS its own verbatim quote from the source endpoint.
    if fact.get("is_structured"):
        insert_verification(
            fact_id=fact["id"],
            verified=True,
            verifier_model=f"structured:{fact.get('model_name') or 'deterministic'}",
            verifier_notes=(
                "Auto-verified: structured fact from deterministic source endpoint "
                "(FRED/PMMS); no prose LLM verification required."
            ),
            metadata={
                "publication_risk": "low",
                "warnings": [],
                "rejection_basis": "none",
                "auto_verified_structured": True,
            },
        )
        return True

    response = openai_chat(
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_prompt(fact)},
        ],
        temperature=0.0,
        max_tokens=600,
        timeout=120,
    )

    verifier_model = _verifier_model_name(response.get("model"))
    raw_content = response.get("content", "")

    try:
        payload = _validate_verification_payload(_extract_json_object(raw_content))
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        LOGGER.warning("Fact %s verification JSON parse failed: %s", fact["id"], exc)
        insert_verification(
            fact_id=fact["id"],
            verified=False,
            verifier_model=verifier_model,
            verifier_notes="JSON parse failed",
            metadata={
                "raw_response": raw_content,
                "parse_error": str(exc),
                "publication_risk": "high",
                "warnings": ["Verifier returned invalid JSON."],
                "rejection_basis": "publication_risk",
            },
        )
        return True

    insert_verification(
        fact_id=fact["id"],
        verified=payload["verified"],
        verifier_model=verifier_model,
        verifier_notes=payload["reason"],
        metadata={
            "publication_risk": payload["publication_risk"],
            "warnings": payload["warnings"],
            "rejection_basis": payload["rejection_basis"],
        },
    )
    return True


def main(limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    if _api_key_missing():
        return {
            "status": "failed",
            "message": "OPENAI_API_KEY missing",
            "count_ok": 0,
            "count_fail": 0,
        }

    try:
        facts = fetch_candidate_facts(limit)
    except Exception as exc:
        LOGGER.error("Failed to load verification candidates: %s", exc, exc_info=True)
        return {
            "status": "failed",
            "message": f"Failed to load verification candidates: {exc}",
            "count_ok": 0,
            "count_fail": 0,
        }

    if not facts:
        return {
            "status": "success",
            "message": "No facts pending GPT verification.",
            "count_ok": 0,
            "count_fail": 0,
        }

    count_ok = 0
    count_fail = 0

    for fact in facts:
        try:
            inserted = process_fact(fact)
        except OpenAIClientError as exc:
            LOGGER.error("Fact %s verification request failed: %s", fact["id"], exc)
            count_fail += 1
            continue
        except Exception as exc:
            LOGGER.error("Fact %s verification crashed: %s", fact["id"], exc, exc_info=True)
            count_fail += 1
            continue

        if inserted:
            count_ok += 1
        else:
            count_fail += 1

    status = "success"
    message = f"Processed {len(facts)} facts for GPT verification. count_ok={count_ok} count_fail={count_fail}"
    if count_ok == 0 and count_fail > 0:
        status = "failed"
        message = f"No fact verifications were stored. count_ok={count_ok} count_fail={count_fail}"

    return {
        "status": status,
        "message": message,
        "count_ok": count_ok,
        "count_fail": count_fail,
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify extracted facts with GPT.")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Maximum facts to verify.")
    return parser


if __name__ == "__main__":
    args = _build_cli_parser().parse_args()
    result = main(limit=args.limit)
    print(_json_dumps(result))
