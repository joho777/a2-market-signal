"""Local-LLM relevance classification for scraped raw documents."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from app.db.connection import get_cursor
from app.extractors._prompts import (
    ALLOWED_CATEGORIES,
    ALLOWED_PRIORITIES,
    ALLOWED_REGIONS,
    relevance_messages,
)
from app.extractors.local_llm_client import LocalLLMError, local_chat
from app.utils.logging import get_logger

LOGGER = get_logger("relevance_classifier")

DEFAULT_LIMIT = 100
TEXT_PREVIEW_CHARS = 6000
RELEVANCE_SCORES = {
    "high": 0.9,
    "medium": 0.6,
    "low": 0.3,
}


def _model_name() -> str:
    return os.environ["LOCAL_MODEL_NAME"]


def _fetch_documents(limit: int) -> list[dict[str, Any]]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT rd.id, rd.title, rd.raw_text, s.region, s.category
            FROM raw_documents rd
            JOIN sources s ON rd.source_id = s.id
            LEFT JOIN document_relevance dr ON rd.id = dr.raw_document_id
            WHERE dr.id IS NULL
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
            "region": row[3],
            "category": row[4],
        }
        for row in rows
    ]


def _safe_json_loads(raw_response: str) -> dict[str, Any]:
    payload = json.loads(raw_response)
    if not isinstance(payload, dict):
        raise ValueError("response root must be a JSON object")
    return payload


def _normalize_result(payload: dict[str, Any]) -> tuple[bool, float | None, str, dict[str, Any]]:
    relevant = payload.get("relevant")
    region = payload.get("region")
    category = payload.get("category")
    priority = payload.get("priority")
    reason = payload.get("reason")

    notes: list[str] = []

    if not isinstance(relevant, bool):
        notes.append("invalid relevant flag")
        relevant = False

    if region not in ALLOWED_REGIONS:
        notes.append(f"invalid region: {region!r}")
        region = "national"

    if category not in ALLOWED_CATEGORIES:
        notes.append(f"invalid category: {category!r}")
        category = "not_relevant"

    if priority not in ALLOWED_PRIORITIES:
        notes.append(f"invalid priority: {priority!r}")
        priority = "low"

    if not isinstance(reason, str) or not reason.strip():
        notes.append("missing reason")
        reason = "invalid or incomplete LLM classification output"
    else:
        reason = reason.strip()

    if category == "not_relevant":
        relevant = False

    relevance_score = 0.0 if category == "not_relevant" else RELEVANCE_SCORES[priority]
    if notes:
        reason = f"{reason} [{'; '.join(notes)}]"

    normalized = {
        "relevant": relevant,
        "region": region,
        "category": category,
        "priority": priority,
        "reason": reason,
    }
    return relevant, relevance_score, reason, normalized


def _insert_classification(
    raw_document_id: int,
    is_relevant: bool,
    relevance_score: float | None,
    reason: str,
    metadata: dict[str, Any],
) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO document_relevance (
                raw_document_id,
                is_relevant,
                relevance_score,
                reason,
                model_name,
                classified_at,
                metadata
            )
            VALUES (%s, %s, %s, %s, %s, NOW(), %s::jsonb)
            """,
            (
                raw_document_id,
                is_relevant,
                relevance_score,
                reason,
                _model_name(),
                json.dumps(metadata, sort_keys=True, default=str),
            ),
        )


def _classify_document(document: dict[str, Any]) -> tuple[bool, str]:
    raw_text = (document["raw_text"] or "")[:TEXT_PREVIEW_CHARS]
    messages = relevance_messages(
        title=document["title"],
        raw_text=raw_text,
        region=document["region"],
        category=document["category"],
    )

    try:
        response = local_chat(messages, temperature=1.0, max_tokens=1024)
        payload = _safe_json_loads(response["content"])
        is_relevant, relevance_score, reason, normalized = _normalize_result(payload)
        metadata = {
            "llm_output": payload,
            "normalized_output": normalized,
            "raw_response": response["content"],
        }
        _insert_classification(
            raw_document_id=document["id"],
            is_relevant=is_relevant,
            relevance_score=relevance_score,
            reason=reason,
            metadata=metadata,
        )
        return True, reason
    except json.JSONDecodeError as exc:
        reason = f"JSON parse failed: {exc}"
        LOGGER.warning("Document %s relevance JSON parse failed: %s", document["id"], exc)
        _insert_classification(
            raw_document_id=document["id"],
            is_relevant=False,
            relevance_score=None,
            reason=reason,
            metadata={
                "raw_response": response["content"] if "response" in locals() else None,
                "parse_error": str(exc),
                "needs_review": True,
            },
        )
        return False, reason
    except (LocalLLMError, ValueError) as exc:
        reason = f"low-confidence-needs-review: {exc}"
        LOGGER.warning("Document %s relevance classification failed: %s", document["id"], exc)
        _insert_classification(
            raw_document_id=document["id"],
            is_relevant=False,
            relevance_score=None,
            reason=reason,
            metadata={
                "raw_response": response["content"] if "response" in locals() else None,
                "error": str(exc),
                "needs_review": True,
            },
        )
        return False, reason


def main(limit: int | None = None) -> dict[str, Any]:
    batch_limit = DEFAULT_LIMIT if limit is None else limit
    count_ok = 0
    count_failed = 0

    try:
        documents = _fetch_documents(batch_limit)
    except Exception as exc:
        message = f"Failed to query unclassified documents: {exc}"
        LOGGER.exception(message)
        return {
            "status": "failed",
            "message": message,
            "count_ok": count_ok,
            "count_failed": 1,
        }

    for document in documents:
        try:
            ok, reason = _classify_document(document)
            if ok:
                count_ok += 1
            else:
                count_failed += 1
            LOGGER.info("Classified raw_document_id=%s: %s", document["id"], reason)
        except Exception as exc:
            count_failed += 1
            LOGGER.exception("Unexpected failure classifying raw_document_id=%s: %s", document["id"], exc)

    status = "success" if count_failed == 0 else "partial_success"
    message = (
        f"Processed {len(documents)} document(s): "
        f"{count_ok} classified, {count_failed} low-confidence/failed"
    )
    return {
        "status": status,
        "message": message,
        "count_ok": count_ok,
        "count_failed": count_failed,
        "count_total": len(documents),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Classify raw documents for extractor relevance.")
    parser.add_argument("--limit", type=int, default=None, help="Max documents to classify.")
    args = parser.parse_args()
    result = main(limit=args.limit)
    print(json.dumps(result, default=str))
    sys.exit(0 if result["status"] != "failed" else 1)
