from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from typing import Any

from app.db.connection import get_cursor
from app.utils.logging import get_logger


LOGGER = get_logger("gates")

DEFAULT_MIN_VERIFIED_FACTS = 3
READY_FOR_REVIEW = "ready_for_review"
BLOCKED = "blocked"


@dataclass
class GateResult:
    publishable: bool
    status: str
    reasons: list[str]


def _coerce_mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _parse_bool(raw_value: str | None, default: bool) -> bool:
    if raw_value is None or not raw_value.strip():
        return default
    return raw_value.strip().lower() in {"1", "true", "yes", "on"}


def _min_verified_facts() -> int:
    raw_value = os.getenv("MIN_VERIFIED_FACTS_FOR_PUBLICATION", "").strip()
    if not raw_value:
        return DEFAULT_MIN_VERIFIED_FACTS
    try:
        return max(0, int(raw_value))
    except ValueError:
        LOGGER.warning(
            "Invalid MIN_VERIFIED_FACTS_FOR_PUBLICATION=%r; defaulting to %s",
            raw_value,
            DEFAULT_MIN_VERIFIED_FACTS,
        )
        return DEFAULT_MIN_VERIFIED_FACTS


def _require_human_approval() -> bool:
    raw_value = os.getenv("REQUIRE_HUMAN_APPROVAL")
    if raw_value is None:
        raw_value = os.getenv("REQUIRE_HUMAN_REVIEW")
    return _parse_bool(raw_value, True)


def _load_briefing(briefing_id: int) -> dict[str, Any]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, briefing_date, fact_ids, metadata, human_reviewed
            FROM briefings
            WHERE id = %s
            """,
            (briefing_id,),
        )
        row = cur.fetchone()

    if not row:
        raise ValueError(f"Briefing {briefing_id} not found")

    return {
        "id": int(row[0]),
        "briefing_date": row[1],
        "fact_ids": [int(item) for item in (row[2] or [])],
        "metadata": _coerce_mapping(row[3]),
        "human_reviewed": bool(row[4]),
    }


def _extract_briefing_payload(metadata: dict[str, Any]) -> dict[str, Any]:
    for key in ("briefing", "final_briefing", "gpt_final_briefing", "briefing_json", "final_json"):
        candidate = _coerce_mapping(metadata.get(key))
        if candidate:
            return candidate

    if any(
        key in metadata
        for key in (
            "title",
            "market_pulse",
            "local_numbers",
            "development_watch",
            "buyer_talking_point",
            "seller_talking_point",
            "agent_action",
            "social_post",
            "sms_blurb",
        )
    ):
        return metadata

    return {}


def _extract_internal_notes(metadata: dict[str, Any]) -> dict[str, Any]:
    payload = _extract_briefing_payload(metadata)
    return _coerce_mapping(payload.get("internal_notes"))


def _load_latest_verifications(fact_ids: list[int]) -> dict[int, dict[str, Any]]:
    if not fact_ids:
        return {}

    with get_cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (fact_id)
                   fact_id,
                   verified,
                   verifier_notes,
                   metadata
            FROM fact_verifications
            WHERE fact_id = ANY(%s)
            ORDER BY fact_id, verified_at DESC, id DESC
            """,
            (fact_ids,),
        )
        rows = cur.fetchall()

    return {
        int(row[0]): {
            "verified": row[1],
            "verifier_notes": row[2],
            "metadata": _coerce_mapping(row[3]),
        }
        for row in rows
    }


def _load_fact_rows(fact_ids: list[int]) -> dict[int, dict[str, Any]]:
    if not fact_ids:
        return {}

    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, source_url
            FROM extracted_facts
            WHERE id = ANY(%s)
            """,
            (fact_ids,),
        )
        rows = cur.fetchall()

    return {
        int(row[0]): {
            "source_url": row[1],
        }
        for row in rows
    }


def _persist_gate_result(briefing_id: int, result: GateResult) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE briefings
            SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb
            WHERE id = %s
            """,
            (
                json.dumps(
                    {
                        "gate_status": result.status,
                        "gate_reasons": result.reasons,
                    },
                    sort_keys=True,
                ),
                briefing_id,
            ),
        )


def evaluate_publication_gates(briefing_id: int) -> GateResult:
    """Run all fail-closed gates against a briefing row."""
    briefing = _load_briefing(briefing_id)
    metadata = _coerce_mapping(briefing["metadata"])
    payload = _extract_briefing_payload(metadata)
    internal_notes = _extract_internal_notes(metadata)

    reasons: list[str] = []
    fact_ids = briefing["fact_ids"]
    verifications = _load_latest_verifications(fact_ids)
    fact_rows = _load_fact_rows(fact_ids)
    verified_fact_ids = sorted(
        fact_id for fact_id, verification in verifications.items() if verification["verified"] is True
    )

    if not metadata or not payload:
        reasons.append("Briefing metadata is empty or missing the final JSON payload.")

    if fact_ids and not verifications:
        reasons.append("No fact_verifications rows found for the briefing's cited facts.")
    elif not fact_ids:
        reasons.append("Briefing does not cite any fact_ids.")

    minimum_verified = _min_verified_facts()
    verified_count = len(verified_fact_ids)
    if verified_count < minimum_verified:
        reasons.append(
            f"verified_count {verified_count} is below MIN_VERIFIED_FACTS_FOR_PUBLICATION={minimum_verified}."
        )

    publication_risk = str(internal_notes.get("publication_risk") or "").strip().lower()
    if publication_risk == "high":
        reasons.append("briefing.metadata.internal_notes.publication_risk is 'high'.")

    for fact_id in fact_ids:
        verification = verifications.get(fact_id)
        if not verification or verification["verified"] is not True:
            reasons.append(f"Fact {fact_id} does not have a verified=TRUE fact_verifications row.")
            continue

        fact_row = fact_rows.get(fact_id)
        if not fact_row or not str(fact_row.get("source_url") or "").strip():
            reasons.append(f"Verified fact {fact_id} is missing a source_url.")

    if _require_human_approval() and not briefing["human_reviewed"]:
        reasons.append("Human approval is required before publication.")

    result = GateResult(
        publishable=not reasons,
        status=READY_FOR_REVIEW if not reasons else BLOCKED,
        reasons=reasons,
    )
    _persist_gate_result(briefing_id, result)
    return result


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate publication gates for a briefing row.")
    parser.add_argument("briefing_id", type=int, help="Briefings.id to evaluate.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_cli_parser().parse_args(argv)
    result = evaluate_publication_gates(args.briefing_id)
    print(json.dumps(asdict(result), sort_keys=True))
    return 0 if result.publishable else 1


if __name__ == "__main__":
    sys.exit(main())
