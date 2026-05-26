"""Local-LLM quote-backed fact extraction for relevant documents."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.db.connection import get_cursor
from app.extractors._prompts import ALLOWED_CATEGORIES, ALLOWED_REGIONS, extraction_messages
from app.extractors.local_llm_client import LocalLLMError, local_chat
from app.utils.logging import get_logger

LOGGER = get_logger("extract_facts")

DEFAULT_LIMIT = 50
CHUNK_THRESHOLD_CHARS = 10000
TARGET_CHUNK_CHARS = 6000
CHUNK_OVERLAP_CHARS = 500


class ChunkProcessingError(Exception):
    """Raised when a chunk response cannot be safely processed."""

    def __init__(self, message: str, raw_response: str | None = None, *, is_json_parse: bool = False):
        super().__init__(message)
        self.raw_response = raw_response
        self.is_json_parse = is_json_parse


def _model_name() -> str:
    return os.environ["LOCAL_MODEL_NAME"]


def _fetch_documents(limit: int) -> list[dict[str, Any]]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT rd.id, rd.title, rd.raw_text, rd.url, s.id as source_id, s.region
            FROM raw_documents rd
            JOIN sources s ON rd.source_id = s.id
            JOIN document_relevance dr ON rd.id = dr.raw_document_id
            LEFT JOIN extracted_facts ef ON ef.raw_document_id = rd.id
            WHERE dr.is_relevant = TRUE
              AND ef.id IS NULL
            ORDER BY rd.id
            LIMIT %s
            """,
            (limit,),
        )
        rows = cur.fetchall()

    return [
        {
            "id": int(row[0]),
            "title": row[1],
            "raw_text": row[2] or "",
            "url": row[3],
            "source_id": int(row[4]),
            "region": row[5],
        }
        for row in rows
    ]


def _split_paragraphs(raw_text: str) -> list[str]:
    paragraphs = [
        paragraph.strip()
        for paragraph in re.split(r"\n\s*\n+", raw_text)
        if paragraph and paragraph.strip()
    ]
    if paragraphs:
        return paragraphs
    return [raw_text.strip()] if raw_text.strip() else []


def _chunk_text(raw_text: str) -> list[str]:
    text = raw_text.strip()
    if not text:
        return []
    if len(text) <= CHUNK_THRESHOLD_CHARS:
        return [text]

    paragraphs = _split_paragraphs(text)
    chunks: list[str] = []
    current_parts: list[str] = []
    current_size = 0

    for paragraph in paragraphs:
        paragraph_size = len(paragraph) + (2 if current_parts else 0)
        if current_parts and current_size + paragraph_size > TARGET_CHUNK_CHARS:
            chunk = "\n\n".join(current_parts).strip()
            chunks.append(chunk)
            overlap = chunk[-CHUNK_OVERLAP_CHARS:].strip()
            current_parts = [overlap] if overlap else []
            current_size = len(overlap)

        current_parts.append(paragraph)
        current_size += len(paragraph) + (2 if current_parts else 0)

    if current_parts:
        chunks.append("\n\n".join(current_parts).strip())

    return [chunk for chunk in chunks if chunk]


def _safe_json_loads(raw_response: str) -> dict[str, Any]:
    payload = json.loads(raw_response)
    if not isinstance(payload, dict):
        raise ValueError("response root must be a JSON object")
    return payload


def _parse_effective_date(raw_value: Any) -> date | None:
    if raw_value in (None, "", "null"):
        return None
    if not isinstance(raw_value, str):
        raise ValueError(f"invalid effective_date type: {type(raw_value).__name__}")
    return date.fromisoformat(raw_value)


def _normalize_metric_value(raw_value: Any) -> Decimal | None:
    if raw_value in (None, "", "null"):
        return None
    try:
        return Decimal(str(raw_value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"invalid metric_value: {raw_value!r}") from exc


def _normalize_fact(raw_fact: dict[str, Any], default_url: str, default_region: str | None) -> dict[str, Any]:
    region = raw_fact.get("region") or default_region or "national"
    category = raw_fact.get("category")
    metric_name = raw_fact.get("metric_name")
    source_quote = raw_fact.get("source_quote")

    if region not in ALLOWED_REGIONS:
        region = default_region or "national"

    if category not in ALLOWED_CATEGORIES:
        raise ValueError(f"invalid category: {category!r}")

    if not isinstance(source_quote, str) or not source_quote.strip():
        raise ValueError("missing source_quote")

    if metric_name is not None and not isinstance(metric_name, str):
        raise ValueError("metric_name must be a string or null")

    confidence = raw_fact.get("confidence")
    if confidence is None:
        confidence = 0.0
    confidence = float(confidence)
    confidence = max(0.0, min(1.0, confidence))

    metric_unit = raw_fact.get("metric_unit")
    if metric_unit is not None and not isinstance(metric_unit, str):
        metric_unit = str(metric_unit)

    fact_text = raw_fact.get("fact")
    if fact_text is not None and not isinstance(fact_text, str):
        fact_text = str(fact_text)

    source_url = raw_fact.get("source_url") or default_url
    if not isinstance(source_url, str) or not source_url.strip():
        source_url = default_url

    return {
        "region": region,
        "category": category,
        "fact": (fact_text or "").strip(),
        "metric_name": (metric_name or "").strip() or None,
        "metric_value": _normalize_metric_value(raw_fact.get("metric_value")),
        "metric_unit": (metric_unit or "").strip() or None,
        "effective_date": _parse_effective_date(raw_fact.get("effective_date")),
        "confidence": confidence,
        "source_quote": source_quote,
        "source_url": source_url.strip(),
    }


def _mark_document_needs_review(raw_document_id: int, error_key: str, details: dict[str, Any]) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE raw_documents
            SET metadata = metadata || %s::jsonb
            WHERE id = %s
            """,
            (
                json.dumps(
                    {
                        error_key: {
                            "status": "low_confidence_needs_review",
                            **details,
                        }
                    },
                    sort_keys=True,
                    default=str,
                ),
                raw_document_id,
            ),
        )


def _insert_fact(document: dict[str, Any], fact: dict[str, Any], metadata: dict[str, Any]) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO extracted_facts (
                raw_document_id,
                source_id,
                source_url,
                fact_type,
                geography,
                metric_name,
                metric_value,
                metric_unit,
                observation_date,
                effective_date,
                source_quote,
                is_structured,
                confidence,
                model_name,
                extracted_at,
                metadata
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, %s, %s, NOW(), %s::jsonb
            )
            """,
            (
                document["id"],
                document["source_id"],
                fact["source_url"],
                "numeric_metric" if fact["metric_value"] is not None else "event",
                fact["region"],
                fact["metric_name"],
                fact["metric_value"],
                fact["metric_unit"],
                fact["effective_date"],
                fact["effective_date"],
                fact["source_quote"],
                fact["confidence"],
                _model_name(),
                json.dumps(metadata, sort_keys=True, default=str),
            ),
        )


def _extract_from_chunk(document: dict[str, Any], chunk_text: str, chunk_index: int, chunk_count: int) -> tuple[list[dict[str, Any]], bool]:
    messages = extraction_messages(chunk_text=chunk_text, url=document["url"])
    response = local_chat(messages, temperature=1.0, max_tokens=2048)
    raw_response = response["content"]
    try:
        payload = _safe_json_loads(raw_response)
    except json.JSONDecodeError as exc:
        raise ChunkProcessingError(str(exc), raw_response, is_json_parse=True) from exc

    facts = payload.get("facts")
    if facts is None:
        raise ChunkProcessingError("missing facts array", raw_response)
    if not isinstance(facts, list):
        raise ChunkProcessingError("facts must be a list", raw_response)

    normalized_facts: list[dict[str, Any]] = []
    for index, raw_fact in enumerate(facts, start=1):
        if not isinstance(raw_fact, dict):
            raise ChunkProcessingError(f"fact #{index} is not an object", raw_response)
        try:
            normalized = _normalize_fact(
                raw_fact=raw_fact,
                default_url=document["url"],
                default_region=document["region"],
            )
        except (ValueError, TypeError) as exc:
            raise ChunkProcessingError(str(exc), raw_response) from exc
        normalized["_metadata"] = {
            "category": normalized["category"],
            "fact": normalized["fact"],
            "chunk_index": chunk_index,
            "chunk_count": chunk_count,
            "llm_output": payload,
            "raw_response": raw_response,
        }
        normalized_facts.append(normalized)
    return normalized_facts, not facts


def _extract_document(document: dict[str, Any]) -> tuple[int, int]:
    raw_text = document["raw_text"]
    chunks = _chunk_text(raw_text)
    if not chunks:
        LOGGER.info("raw_document_id=%s has no text; no facts extracted", document["id"])
        return 0, 0

    # Cap to MAX_CHUNKS_PER_DOC to avoid extraction hell on giant pages (e.g. Legistar
    # calendar HTML that produces 100+ chunks of mostly nav/boilerplate). Real extractable
    # content from a single source is rarely beyond ~20 chunks; the rest is noise.
    MAX_CHUNKS_PER_DOC = int(os.environ.get("MAX_CHUNKS_PER_DOC", "20"))
    if len(chunks) > MAX_CHUNKS_PER_DOC:
        LOGGER.warning(
            "raw_document_id=%s has %d chunks; capping to %d to prevent timeout cascade",
            document["id"],
            len(chunks),
            MAX_CHUNKS_PER_DOC,
        )
        chunks = chunks[:MAX_CHUNKS_PER_DOC]

    inserted = 0
    failed = 0
    seen_keys: set[tuple[Any, ...]] = set()

    for chunk_index, chunk_text in enumerate(chunks, start=1):
        try:
            facts, empty = _extract_from_chunk(document, chunk_text, chunk_index, len(chunks))
            if empty:
                LOGGER.info(
                    "raw_document_id=%s chunk=%s/%s no facts extracted",
                    document["id"],
                    chunk_index,
                    len(chunks),
                )
                continue

            for fact in facts:
                dedupe_key = (
                    fact["region"],
                    fact["category"],
                    fact["fact"],
                    fact["metric_name"],
                    str(fact["metric_value"]),
                    fact["metric_unit"],
                    fact["effective_date"],
                    fact["source_quote"],
                    fact["source_url"],
                )
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                _insert_fact(document, fact, fact["_metadata"])
                inserted += 1
        except ChunkProcessingError as exc:
            failed += 1
            if exc.is_json_parse:
                LOGGER.warning(
                    "raw_document_id=%s chunk=%s/%s JSON parse failed: %s",
                    document["id"],
                    chunk_index,
                    len(chunks),
                    exc,
                )
            else:
                LOGGER.warning(
                    "raw_document_id=%s chunk=%s/%s extraction failed: %s",
                    document["id"],
                    chunk_index,
                    len(chunks),
                    exc,
                )
            _mark_document_needs_review(
                document["id"],
                "fact_extraction_error",
                {
                    "chunk_index": chunk_index,
                    "chunk_count": len(chunks),
                    "error": str(exc),
                    "raw_response": exc.raw_response,
                },
            )
        except LocalLLMError as exc:
            failed += 1
            LOGGER.warning(
                "raw_document_id=%s chunk=%s/%s extraction failed: %s",
                document["id"],
                chunk_index,
                len(chunks),
                exc,
            )
            _mark_document_needs_review(
                document["id"],
                "fact_extraction_error",
                {
                    "chunk_index": chunk_index,
                    "chunk_count": len(chunks),
                    "error": str(exc),
                    "raw_response": None,
                },
            )

    if inserted == 0 and failed == 0:
        LOGGER.info("raw_document_id=%s no facts extracted", document["id"])

    return inserted, failed


def main(limit: int | None = None) -> dict[str, Any]:
    batch_limit = DEFAULT_LIMIT if limit is None else limit
    count_ok = 0
    count_failed = 0

    try:
        documents = _fetch_documents(batch_limit)
    except Exception as exc:
        message = f"Failed to query relevant documents: {exc}"
        LOGGER.exception(message)
        return {
            "status": "failed",
            "message": message,
            "count_ok": count_ok,
            "count_failed": 1,
        }

    for document in documents:
        try:
            inserted, failed = _extract_document(document)
            count_ok += inserted
            count_failed += failed
        except Exception as exc:
            count_failed += 1
            LOGGER.exception("Unexpected extraction failure for raw_document_id=%s: %s", document["id"], exc)

    status = "success" if count_failed == 0 else "partial_success"
    message = (
        f"Processed {len(documents)} document(s): "
        f"{count_ok} fact(s) inserted, {count_failed} chunk/document failure(s)"
    )
    return {
        "status": status,
        "message": message,
        "count_ok": count_ok,
        "count_failed": count_failed,
        "count_total": len(documents),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Extract quote-backed facts from relevant documents.")
    parser.add_argument("--limit", type=int, default=None, help="Max documents to process.")
    args = parser.parse_args()
    result = main(limit=args.limit)
    print(json.dumps(result, default=str))
    sys.exit(0 if result["status"] != "failed" else 1)
