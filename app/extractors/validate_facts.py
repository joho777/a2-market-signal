"""Deterministic validation for unstructured extracted facts."""

from __future__ import annotations

import argparse
import calendar
import json
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.db.connection import get_cursor
from app.extractors._prompts import ALLOWED_CATEGORIES
from app.utils.logging import get_logger

LOGGER = get_logger("validate_facts")

DEFAULT_LIMIT = 200


def _today() -> date:
    return date.today()


def _subtract_months(value: date, months: int) -> date:
    month_index = value.month - 1 - months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _fetch_facts(limit: int) -> list[dict[str, Any]]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT
                ef.id,
                ef.source_quote,
                ef.source_url,
                ef.metric_value,
                ef.observation_date,
                ef.geography,
                ef.metric_name,
                ef.metadata,
                rd.raw_text
            FROM extracted_facts ef
            LEFT JOIN raw_documents rd ON ef.raw_document_id = rd.id
            WHERE ef.metadata->>'validated' IS NULL
              AND ef.is_structured = FALSE
            ORDER BY ef.id
            LIMIT %s
            """,
            (limit,),
        )
        rows = cur.fetchall()

    return [
        {
            "id": int(row[0]),
            "source_quote": row[1],
            "source_url": row[2],
            "metric_value": row[3],
            "observation_date": row[4],
            "geography": row[5],
            "metric_name": row[6],
            "metadata": row[7] or {},
            "raw_text": row[8] or "",
        }
        for row in rows
    ]


def _metric_value_is_valid(metric_value: Any) -> bool:
    if metric_value is None:
        return True
    if isinstance(metric_value, Decimal):
        return True
    try:
        Decimal(str(metric_value))
        return True
    except (InvalidOperation, TypeError, ValueError):
        return False


def _observation_date_is_valid(observation_date: Any) -> bool:
    if observation_date is None:
        return True
    if isinstance(observation_date, date):
        return True
    if isinstance(observation_date, str):
        try:
            date.fromisoformat(observation_date)
            return True
        except ValueError:
            return False
    return False


def _validate_fact(fact: dict[str, Any]) -> tuple[str, str, bool, str | None]:
    metadata = fact["metadata"]
    category = metadata.get("category")

    if not fact["source_quote"] or not str(fact["source_quote"]).strip():
        return "rejected", "missing source_quote", False, None

    if fact["source_quote"] not in (fact["raw_text"] or ""):
        return "rejected", "quote not found in source text", False, None

    if not fact["source_url"] or not str(fact["source_url"]).strip():
        return "rejected", "missing source_url", False, None

    if category not in ALLOWED_CATEGORIES:
        return "rejected", f"bad category: {category!r}", False, None

    if not _metric_value_is_valid(fact["metric_value"]):
        return "rejected", "bad metric value", False, None

    if not _observation_date_is_valid(fact["observation_date"]):
        return "rejected", "unparseable observation_date", False, None

    observation_date = fact["observation_date"]
    if isinstance(observation_date, str):
        observation_date = date.fromisoformat(observation_date)

    stale = False
    warning = None
    if isinstance(observation_date, date):
        cutoff = _subtract_months(_today(), 18)
        if observation_date < cutoff:
            stale = True
            warning = f"observation_date older than 18 months ({observation_date.isoformat()})"
            return "flagged_stale", warning, stale, warning

    return "passed", "passed validation", stale, warning


def _update_fact_validation(fact_id: int, status: str, reason: str, stale: bool, warning: str | None) -> None:
    payload = {
        "validated": True,
        "validation_status": status,
        "validation_reason": reason,
        "stale": stale,
    }
    if warning:
        payload["validation_warning"] = warning
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE extracted_facts
            SET metadata = metadata || %s::jsonb
            WHERE id = %s
            """,
            (json.dumps(payload, sort_keys=True, default=str), fact_id),
        )


def main(limit: int | None = None) -> dict[str, Any]:
    batch_limit = DEFAULT_LIMIT if limit is None else limit
    count_ok = 0
    count_failed = 0
    count_flagged = 0

    try:
        facts = _fetch_facts(batch_limit)
    except Exception as exc:
        message = f"Failed to query unvalidated facts: {exc}"
        LOGGER.exception(message)
        return {
            "status": "failed",
            "message": message,
            "count_ok": count_ok,
            "count_failed": 1,
        }

    for fact in facts:
        try:
            status, reason, stale, warning = _validate_fact(fact)
            _update_fact_validation(fact["id"], status, reason, stale, warning)
            if status == "rejected":
                count_failed += 1
            else:
                count_ok += 1
                if status == "flagged_stale":
                    count_flagged += 1
            LOGGER.info("Validated fact_id=%s status=%s reason=%s", fact["id"], status, reason)
        except Exception as exc:
            count_failed += 1
            LOGGER.exception("Unexpected validation failure for fact_id=%s: %s", fact["id"], exc)

    status = "success" if count_failed == 0 else "partial_success"
    message = (
        f"Validated {len(facts)} fact(s): "
        f"{count_ok} passed/flagged, {count_flagged} stale flag(s), {count_failed} rejected/failed"
    )
    return {
        "status": status,
        "message": message,
        "count_ok": count_ok,
        "count_failed": count_failed,
        "count_flagged_stale": count_flagged,
        "count_total": len(facts),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Validate extracted facts deterministically.")
    parser.add_argument("--limit", type=int, default=None, help="Max facts to validate.")
    args = parser.parse_args()
    result = main(limit=args.limit)
    print(json.dumps(result, default=str))
    sys.exit(0 if result["status"] != "failed" else 1)
