"""Local-LLM first-pass signal generation from validated facts."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from typing import Any

from app.db.connection import get_cursor
from app.extractors._prompts import (
    ALLOWED_REGIONS,
    ALLOWED_SCOPE_LABELS,
    ALLOWED_SIGNAL_TYPES,
    signal_messages,
)
from app.extractors.local_llm_client import LocalLLMError, local_chat
from app.utils.logging import get_logger

LOGGER = get_logger("generate_signals")

DEFAULT_LIMIT = 200


class SignalGenerationError(Exception):
    """Raised when a signal response cannot be safely processed."""

    def __init__(self, message: str, raw_response: str | None = None, *, is_json_parse: bool = False):
        super().__init__(message)
        self.raw_response = raw_response
        self.is_json_parse = is_json_parse


def _model_name() -> str:
    return os.environ["LOCAL_MODEL_NAME"]


def _fetch_facts(limit: int) -> list[dict[str, Any]]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT
                ef.id,
                ef.geography,
                ef.metric_name,
                ef.metric_value,
                ef.metric_unit,
                ef.observation_date,
                ef.source_quote,
                ef.source_url,
                ef.confidence,
                ef.fact_type,
                ef.metadata
            FROM extracted_facts ef
            WHERE (ef.metadata->>'validation_status' IN ('passed', 'flagged_stale'))
              AND ef.id NOT IN (SELECT unnest(supporting_fact_ids) FROM signals)
            ORDER BY ef.id
            LIMIT %s
            """,
            (limit,),
        )
        rows = cur.fetchall()

    return [
        {
            "id": int(row[0]),
            "geography": row[1],
            "metric_name": row[2],
            "metric_value": row[3],
            "metric_unit": row[4],
            "observation_date": row[5],
            "source_quote": row[6],
            "source_url": row[7],
            "confidence": row[8],
            "fact_type": row[9],
            "metadata": row[10] or {},
        }
        for row in rows
    ]


def _group_facts(facts: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for fact in facts:
        category = fact["metadata"].get("category") or fact["fact_type"]
        geography = fact["geography"] or "national"
        grouped[(geography, category)].append(fact)
    return grouped


def _safe_json_loads(raw_response: str) -> dict[str, Any]:
    payload = json.loads(raw_response)
    if not isinstance(payload, dict):
        raise ValueError("response root must be a JSON object")
    return payload


def _normalize_signal(payload: dict[str, Any], default_region: str) -> dict[str, Any]:
    signal_type = payload.get("signal_type")
    headline = payload.get("headline")
    summary = payload.get("summary")
    implication = payload.get("implication_for_agents")
    confidence = payload.get("confidence")
    region = payload.get("region") or default_region
    scope_label = payload.get("scope_label")

    if signal_type not in ALLOWED_SIGNAL_TYPES:
        raise ValueError(f"invalid signal_type: {signal_type!r}")
    if region not in ALLOWED_REGIONS:
        raise ValueError(f"invalid region: {region!r}")
    if scope_label not in ALLOWED_SCOPE_LABELS:
        raise ValueError(f"invalid scope_label: {scope_label!r}")
    if not isinstance(headline, str) or not headline.strip():
        raise ValueError("missing headline")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("missing summary")
    if not isinstance(implication, str) or not implication.strip():
        raise ValueError("missing implication_for_agents")

    try:
        confidence = max(0.0, min(1.0, float(confidence)))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid confidence: {confidence!r}") from exc

    return {
        "signal_type": signal_type,
        "headline": headline.strip(),
        "summary": summary.strip(),
        "implication_for_agents": implication.strip(),
        "confidence": confidence,
        "region": region,
        "scope_label": scope_label,
    }


def _mark_facts_needs_review(fact_ids: list[int], details: dict[str, Any]) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE extracted_facts
            SET metadata = metadata || %s::jsonb
            WHERE id = ANY(%s)
            """,
            (
                json.dumps(
                    {
                        "signal_generation_status": "low_confidence_needs_review",
                        **details,
                    },
                    sort_keys=True,
                    default=str,
                ),
                fact_ids,
            ),
        )


def _insert_signal(signal: dict[str, Any], supporting_fact_ids: list[int], category: str) -> None:
    summary = (
        f"{signal['headline']}\n\n"
        f"{signal['summary']}\n\n"
        f"For agents: {signal['implication_for_agents']}"
    )
    metadata = {
        **signal,
        "category": category,
        "supporting_fact_ids": supporting_fact_ids,
    }
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO signals (
                signal_type,
                geography,
                summary,
                supporting_fact_ids,
                model_name,
                generated_at,
                metadata
            )
            VALUES (%s, %s, %s, %s, %s, NOW(), %s::jsonb)
            """,
            (
                signal["signal_type"],
                signal["region"],
                summary,
                supporting_fact_ids,
                _model_name(),
                json.dumps(metadata, sort_keys=True, default=str),
            ),
        )


def _generate_group_signal(geography: str, category: str, facts: list[dict[str, Any]]) -> tuple[bool, str]:
    prompt_facts = [
        {
            "fact_id": fact["id"],
            "category": fact["metadata"].get("category") or fact["fact_type"],
            "metric_name": fact["metric_name"],
            "metric_value": fact["metric_value"],
            "metric_unit": fact["metric_unit"],
            "observation_date": fact["observation_date"],
            "source_quote": fact["source_quote"],
            "source_url": fact["source_url"],
            "confidence": fact["confidence"],
            "fact": fact["metadata"].get("fact"),
            "validation_status": fact["metadata"].get("validation_status"),
            "stale": fact["metadata"].get("stale"),
        }
        for fact in facts
    ]
    fact_ids = [fact["id"] for fact in facts]

    try:
        response = local_chat(
            signal_messages(geography=geography, category=category, facts=prompt_facts),
            temperature=1.0,
            max_tokens=2048,
        )
        raw_response = response["content"]
        try:
            payload = _safe_json_loads(raw_response)
        except json.JSONDecodeError as exc:
            raise SignalGenerationError(str(exc), raw_response, is_json_parse=True) from exc
        try:
            signal = _normalize_signal(payload, default_region=geography)
        except (TypeError, ValueError) as exc:
            raise SignalGenerationError(str(exc), raw_response) from exc
        signal["raw_response"] = raw_response
        _insert_signal(signal, fact_ids, category)
        return True, signal["headline"]
    except SignalGenerationError as exc:
        if exc.is_json_parse:
            LOGGER.warning(
                "Signal generation JSON parse failed for geography=%s category=%s: %s",
                geography,
                category,
                exc,
            )
        else:
            LOGGER.warning(
                "Signal generation failed for geography=%s category=%s: %s",
                geography,
                category,
                exc,
            )
        _mark_facts_needs_review(
            fact_ids,
            {
                "signal_generation_error": str(exc),
                "raw_response": exc.raw_response,
            },
        )
        return False, str(exc)
    except LocalLLMError as exc:
        LOGGER.warning(
            "Signal generation failed for geography=%s category=%s: %s",
            geography,
            category,
            exc,
        )
        _mark_facts_needs_review(
            fact_ids,
            {
                "signal_generation_error": str(exc),
                "raw_response": None,
            },
        )
        return False, str(exc)


def main(limit: int | None = None) -> dict[str, Any]:
    batch_limit = DEFAULT_LIMIT if limit is None else limit
    count_ok = 0
    count_failed = 0

    try:
        facts = _fetch_facts(batch_limit)
    except Exception as exc:
        message = f"Failed to query validated facts: {exc}"
        LOGGER.exception(message)
        return {
            "status": "failed",
            "message": message,
            "count_ok": count_ok,
            "count_failed": 1,
        }

    grouped = _group_facts(facts)
    for (geography, category), group_facts in grouped.items():
        try:
            ok, detail = _generate_group_signal(geography, category, group_facts)
            if ok:
                count_ok += 1
                LOGGER.info(
                    "Generated signal for geography=%s category=%s headline=%s",
                    geography,
                    category,
                    detail,
                )
            else:
                count_failed += 1
        except Exception as exc:
            count_failed += 1
            LOGGER.exception(
                "Unexpected signal generation failure for geography=%s category=%s: %s",
                geography,
                category,
                exc,
            )

    status = "success" if count_failed == 0 else "partial_success"
    message = (
        f"Processed {len(grouped)} fact group(s): "
        f"{count_ok} signal(s) inserted, {count_failed} failed"
    )
    return {
        "status": status,
        "message": message,
        "count_ok": count_ok,
        "count_failed": count_failed,
        "count_total_groups": len(grouped),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate signals from validated facts.")
    parser.add_argument("--limit", type=int, default=None, help="Max facts to consider.")
    args = parser.parse_args()
    result = main(limit=args.limit)
    print(json.dumps(result, default=str))
    sys.exit(0 if result["status"] != "failed" else 1)
