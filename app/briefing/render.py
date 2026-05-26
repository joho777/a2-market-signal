"""Render markdown artifacts for daily briefings and verification reports."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from app.db.connection import get_cursor
from app.utils.logging import get_logger


LOGGER = get_logger("briefing_render")

PLACEHOLDER_TEXT = "No major verified update today."
STALE_FACT_THRESHOLD_MONTHS = 3
TEMPLATE_ENV = Environment(
    loader=FileSystemLoader("app/briefing/templates"),
    autoescape=False,
)
BRIEFING_OUTPUT_DIR = Path(os.getenv("BRIEFING_DIR", "data/briefings"))
VERIFICATION_OUTPUT_DIR = Path("data/verification")


def render_daily_brief(briefing_id: int) -> str:
    """Load briefing row + GPT JSON from briefings.metadata, render daily_brief.md.j2."""
    briefing_row = _load_briefing_row(briefing_id)
    payload, metadata = _extract_briefing_payload(briefing_row["metadata"])
    fact_ids = _normalize_fact_ids(briefing_row["fact_ids"])

    source_entries = _normalize_source_entries(payload.get("sources"))
    if not source_entries:
        source_entries = _load_source_entries_from_facts(fact_ids)

    verification_counts = _load_verification_counts(fact_ids)
    internal_notes = _normalize_internal_notes(payload, metadata, verification_counts)

    context = {
        "title": _first_non_empty(
            _normalize_text(payload.get("title"), allow_placeholder=False),
            _normalize_text(metadata.get("title"), allow_placeholder=False),
            f"Ann Arbor Market Briefing — {briefing_row['briefing_date'].isoformat()}",
        ),
        "top_three": _normalize_section(payload.get("top_three")),
        "what_changed": _normalize_text(payload.get("what_changed")),
        "market_pulse": _normalize_section(payload.get("market_pulse")),
        "development_watch": _normalize_section(payload.get("development_watch")),
        "mortgage_macro": _normalize_section(payload.get("mortgage_macro")),
        "buyer_conversation": _normalize_section(payload.get("buyer_conversation")),
        "seller_conversation": _normalize_section(payload.get("seller_conversation")),
        "client_explainer": _normalize_section(payload.get("client_explainer")),
        "copy_blocks": _normalize_copy_blocks(payload.get("copy_blocks")),
        "agent_action": _normalize_text(payload.get("agent_action")),
        "sources": source_entries,
        "internal_notes": internal_notes,
    }
    return TEMPLATE_ENV.get_template("daily_brief.md.j2").render(**context).strip() + "\n"


def render_verification_report(briefing_date: date) -> str:
    """Aggregate counts and details from extracted_facts + fact_verifications, render verification_report.md.j2.

    Writes to data/verification/<date>-verification.md and returns the markdown string.
    """
    briefing_metadata = _load_briefing_metadata_by_date(briefing_date)
    report_context = _build_verification_report_context(briefing_date, briefing_metadata)
    markdown = TEMPLATE_ENV.get_template("verification_report.md.j2").render(**report_context).strip() + "\n"

    output_path = VERIFICATION_OUTPUT_DIR / f"{briefing_date.isoformat()}-verification.md"
    _write_output(output_path, markdown)
    LOGGER.info("Wrote verification report to %s", output_path)
    return markdown


def render_and_store_briefing(briefing_id: int) -> dict:
    """Render the daily brief, UPDATE briefings.markdown, also write data/briefings/<date>-brief.md."""
    briefing_row = _load_briefing_row(briefing_id)
    markdown = render_daily_brief(briefing_id)

    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE briefings
            SET markdown = %s
            WHERE id = %s
            """,
            (markdown, briefing_id),
        )

    output_path = BRIEFING_OUTPUT_DIR / f"{briefing_row['briefing_date'].isoformat()}-brief.md"
    _write_output(output_path, markdown)
    LOGGER.info("Stored briefing %s markdown and wrote %s", briefing_id, output_path)

    return {
        "status": "success",
        "message": f"Rendered briefing {briefing_id}",
        "briefing_id": briefing_id,
        "output_path": str(output_path),
    }


def _load_briefing_row(briefing_id: int) -> dict[str, Any]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, briefing_date, fact_ids, metadata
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
        "fact_ids": row[2] or [],
        "metadata": row[3],
    }


def _load_briefing_metadata_by_date(briefing_date: date) -> dict[str, Any]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT metadata
            FROM briefings
            WHERE briefing_date = %s
            ORDER BY id DESC
            LIMIT 1
            """,
            (briefing_date,),
        )
        row = cur.fetchone()

    return _coerce_mapping(row[0]) if row else {}


def _extract_briefing_payload(metadata: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    metadata_dict = _coerce_mapping(metadata)
    for key in (
        "briefing",
        "final_briefing",
        "gpt_final_briefing",
        "briefing_json",
        "final_json",
    ):
        candidate = _coerce_mapping(metadata_dict.get(key))
        if candidate:
            return candidate, metadata_dict

    if any(
        key in metadata_dict
        for key in (
            "title",
            "top_three",
            "market_pulse",
            "development_watch",
            "mortgage_macro",
            "buyer_conversation",
            "seller_conversation",
            "client_explainer",
            "copy_blocks",
            "agent_action",
        )
    ):
        return metadata_dict, metadata_dict

    return {}, metadata_dict


def _normalize_copy_blocks(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {
            "email": _normalize_text(value.get("email")),
            "sms": _normalize_text(value.get("sms")),
            "social": _normalize_text(value.get("social")),
        }
    return {"email": PLACEHOLDER_TEXT, "sms": PLACEHOLDER_TEXT, "social": PLACEHOLDER_TEXT}


def _normalize_section(value: Any) -> dict[str, Any]:
    if isinstance(value, list):
        parts = [_normalize_text(item, allow_placeholder=False) for item in value]
        text = "\n".join(part for part in parts if part) or PLACEHOLDER_TEXT
        fact_ids: list[int] = []
    elif isinstance(value, dict):
        text = _normalize_text(value.get("text"))
        fact_ids = _normalize_fact_ids(value.get("fact_ids") or value.get("supporting_fact_ids"))
    else:
        text = _normalize_text(value)
        fact_ids = []

    return {
        "text": text,
        "fact_ids": fact_ids,
        "fact_ids_text": _format_fact_ids(fact_ids),
    }


def _normalize_list_section(value: Any) -> dict[str, Any]:
    items: list[dict[str, Any]] = []

    if isinstance(value, dict) and isinstance(value.get("items"), list):
        raw_items = value.get("items") or []
    elif isinstance(value, list):
        raw_items = value
    else:
        raw_items = [value]

    for item in raw_items:
        if isinstance(item, dict):
            text = _normalize_text(item.get("text"))
            fact_ids = _normalize_fact_ids(item.get("fact_ids") or item.get("supporting_fact_ids"))
        else:
            text = _normalize_text(item)
            fact_ids = []
        if text:
            items.append(
                {
                    "text": text,
                    "fact_ids": fact_ids,
                    "fact_ids_text": _format_fact_ids(fact_ids),
                }
            )

    if not items:
        items.append({"text": PLACEHOLDER_TEXT, "fact_ids": [], "fact_ids_text": ""})

    return {
        "items": items,
        "has_multiple": len(items) > 1,
    }


def _normalize_source_entries(value: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for item in _coerce_list(value):
        if not isinstance(item, dict):
            continue
        name = _first_non_empty(_normalize_text(item.get("name"), allow_placeholder=False), "Unknown Source")
        url = _first_non_empty(
            _normalize_text(item.get("url"), allow_placeholder=False),
            _normalize_text(item.get("source_url"), allow_placeholder=False),
            "",
        )
        fact_ids = _normalize_fact_ids(item.get("fact_ids") or item.get("supporting_fact_ids"))
        entries.append(
            {
                "name": name,
                "url": url,
                "fact_ids": fact_ids,
                "fact_ids_text": _format_fact_ids(fact_ids),
            }
        )
    return entries


def _load_source_entries_from_facts(fact_ids: list[int]) -> list[dict[str, Any]]:
    if not fact_ids:
        return []

    grouped: dict[tuple[str, str], list[int]] = defaultdict(list)
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT s.name, ef.source_url, ef.id
            FROM extracted_facts ef
            JOIN sources s ON s.id = ef.source_id
            WHERE ef.id = ANY(%s)
            ORDER BY s.name, ef.id
            """,
            (fact_ids,),
        )
        rows = cur.fetchall()

    for name, source_url, fact_id in rows:
        grouped[(str(name), str(source_url))].append(int(fact_id))

    entries = []
    for (name, source_url), grouped_fact_ids in grouped.items():
        entries.append(
            {
                "name": name,
                "url": source_url,
                "fact_ids": grouped_fact_ids,
                "fact_ids_text": _format_fact_ids(grouped_fact_ids),
            }
        )
    return entries


def _load_verification_counts(fact_ids: list[int]) -> dict[str, int]:
    if not fact_ids:
        return {"verified_count": 0, "rejected_count": 0}

    with get_cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (fact_id) fact_id, verified
            FROM fact_verifications
            WHERE fact_id = ANY(%s)
            ORDER BY fact_id, verified_at DESC, id DESC
            """,
            (fact_ids,),
        )
        rows = cur.fetchall()

    verified_count = sum(1 for _, verified in rows if verified is True)
    rejected_count = sum(1 for _, verified in rows if verified is False)
    return {"verified_count": verified_count, "rejected_count": rejected_count}


def _normalize_internal_notes(
    payload: dict[str, Any],
    metadata: dict[str, Any],
    verification_counts: dict[str, int],
) -> dict[str, Any]:
    notes = _coerce_mapping(payload.get("internal_verification_notes"))
    if not notes:
        notes = _coerce_mapping(metadata.get("internal_verification_notes"))

    confidence = _first_non_empty(
        _stringify(notes.get("confidence")),
        _stringify(metadata.get("confidence")),
        "unspecified",
    )
    weaknesses = _normalize_freeform(
        notes.get("weaknesses") or metadata.get("weaknesses"),
        default="None noted.",
    )
    publication_risk = _first_non_empty(
        _normalize_risk(notes.get("publication_risk")),
        _normalize_risk(metadata.get("publication_risk")),
        "unspecified",
    )

    verified_count = _coerce_int(notes.get("verified_count"))
    if verified_count is None:
        verified_count = verification_counts["verified_count"]

    rejected_count = _coerce_int(notes.get("rejected_count"))
    if rejected_count is None:
        rejected_count = verification_counts["rejected_count"]

    return {
        "confidence": confidence,
        "weaknesses": weaknesses,
        "verified_count": verified_count,
        "rejected_count": rejected_count,
        "publication_risk": publication_risk,
    }


def _build_verification_report_context(briefing_date: date, briefing_metadata: dict[str, Any]) -> dict[str, Any]:
    fact_rows = _load_report_fact_rows(briefing_date)
    fact_ids = [row["id"] for row in fact_rows]
    verification_rows = _load_latest_verifications_by_fact(fact_ids, briefing_date)

    explicit_report = _extract_report_metadata(briefing_metadata)

    stale_facts = _build_stale_fact_rows(fact_rows, briefing_date)
    warnings = _build_warnings(fact_rows, verification_rows, stale_facts, explicit_report)
    local_validation = _compute_local_validation_total(fact_rows)

    source_coverage = _build_source_coverage(fact_rows, verification_rows)
    rejected_facts = _build_rejected_fact_rows(fact_rows, verification_rows)

    publication_risk = _first_non_empty(
        _normalize_risk(explicit_report.get("publication_risk")),
        _infer_publication_risk(
            candidate_count=len(fact_rows),
            verified_count=sum(1 for row in verification_rows.values() if row["verified"] is True),
            rejected_count=sum(1 for row in verification_rows.values() if row["verified"] is False),
            stale_count=len(stale_facts),
        ),
    )

    weak_data_notes = _first_non_empty(
        _normalize_freeform(explicit_report.get("weak_data_notes"), default=""),
        _derive_weak_data_notes(local_validation["used_fallback"], rejected_facts, stale_facts),
        "No major weak data notes.",
    )

    return {
        "date": briefing_date.isoformat(),
        "totals": {
            "candidate": len(fact_rows),
            "locally_validated": local_validation["count"],
            "gpt_verified": sum(1 for row in verification_rows.values() if row["verified"] is True),
            "rejected": sum(1 for row in verification_rows.values() if row["verified"] is False),
        },
        "publication_risk": publication_risk,
        "rejected_facts": rejected_facts,
        "warnings": warnings,
        "stale_facts": stale_facts,
        "source_coverage": source_coverage,
        "weak_data_notes": weak_data_notes,
    }


def _load_report_fact_rows(briefing_date: date) -> list[dict[str, Any]]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT ef.id,
                   ef.metric_name,
                   ef.fact_type,
                   ef.source_url,
                   ef.observation_date,
                   ef.extracted_at::date,
                   ef.metadata,
                   ef.source_quote,
                   s.name
            FROM extracted_facts ef
            JOIN sources s ON s.id = ef.source_id
            WHERE ef.extracted_at::date = %s
               OR EXISTS (
                    SELECT 1
                    FROM fact_verifications fv
                    WHERE fv.fact_id = ef.id
                      AND fv.verified_at::date = %s
               )
            ORDER BY ef.id
            """,
            (briefing_date, briefing_date),
        )
        rows = cur.fetchall()

    return [
        {
            "id": int(row[0]),
            "metric": _first_non_empty(_normalize_text(row[1], allow_placeholder=False), str(row[2])),
            "source_url": str(row[3]),
            "observation_date": row[4],
            "extracted_date": row[5],
            "metadata": _coerce_mapping(row[6]),
            "source_quote": _normalize_text(row[7], allow_placeholder=False),
            "source_name": str(row[8]),
        }
        for row in rows
    ]


def _load_latest_verifications_by_fact(fact_ids: list[int], briefing_date: date) -> dict[int, dict[str, Any]]:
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
              AND verified_at::date <= %s
            ORDER BY fact_id, verified_at DESC, id DESC
            """,
            (fact_ids, briefing_date),
        )
        rows = cur.fetchall()

    return {
        int(row[0]): {
            "verified": row[1],
            "verifier_notes": _normalize_text(row[2], allow_placeholder=False),
            "metadata": _coerce_mapping(row[3]),
        }
        for row in rows
    }


def _build_rejected_fact_rows(
    fact_rows: list[dict[str, Any]],
    verification_rows: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    rejected = []
    for fact in fact_rows:
        verification = verification_rows.get(fact["id"])
        if not verification or verification["verified"] is not False:
            continue

        rejected.append(
            {
                "id": fact["id"],
                "metric": fact["metric"],
                "source_url": fact["source_url"],
                "reason": _first_non_empty(
                    _normalize_text(verification["metadata"].get("reason"), allow_placeholder=False),
                    verification["verifier_notes"],
                    "Rejected by verifier.",
                ),
                "basis": _first_non_empty(
                    _normalize_text(verification["metadata"].get("basis"), allow_placeholder=False),
                    fact["source_quote"],
                    "No basis provided.",
                ),
            }
        )
    return rejected


def _build_stale_fact_rows(fact_rows: list[dict[str, Any]], briefing_date: date) -> list[dict[str, Any]]:
    stale_facts = []
    for fact in fact_rows:
        observation_date = fact["observation_date"]
        if not observation_date:
            continue

        age_months = _months_between(observation_date, briefing_date)
        if age_months < STALE_FACT_THRESHOLD_MONTHS:
            continue

        stale_facts.append(
            {
                "id": fact["id"],
                "metric": fact["metric"],
                "observation_date": observation_date.isoformat(),
                "age_months": age_months,
            }
        )
    return stale_facts


def _build_source_coverage(
    fact_rows: list[dict[str, Any]],
    verification_rows: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    coverage: dict[str, dict[str, Any]] = {}
    for fact in fact_rows:
        entry = coverage.setdefault(
            fact["source_name"],
            {"name": fact["source_name"], "verified_count": 0, "rejected_count": 0},
        )
        verification = verification_rows.get(fact["id"])
        if not verification:
            continue
        if verification["verified"] is True:
            entry["verified_count"] += 1
        elif verification["verified"] is False:
            entry["rejected_count"] += 1

    return sorted(
        coverage.values(),
        key=lambda item: (-item["verified_count"], item["rejected_count"] * -1, item["name"].lower()),
    )


def _build_warnings(
    fact_rows: list[dict[str, Any]],
    verification_rows: dict[int, dict[str, Any]],
    stale_facts: list[dict[str, Any]],
    explicit_report: dict[str, Any],
) -> list[str]:
    warnings = []
    for item in _coerce_list(explicit_report.get("warnings")):
        text = _normalize_text(item, allow_placeholder=False)
        if text:
            warnings.append(text)

    if not fact_rows:
        warnings.append("No candidate facts found for this report date.")
    if fact_rows and not verification_rows:
        warnings.append("No fact_verifications found for the candidate facts.")
    if stale_facts:
        warnings.append(
            f"{len(stale_facts)} fact(s) are at least {STALE_FACT_THRESHOLD_MONTHS} months old."
        )

    return _dedupe_preserve_order(warnings)


def _compute_local_validation_total(fact_rows: list[dict[str, Any]]) -> dict[str, Any]:
    detected_values: list[bool] = []
    for fact in fact_rows:
        flag = _extract_validation_flag(fact["metadata"])
        if flag is not None:
            detected_values.append(flag)

    if not fact_rows:
        return {"count": 0, "used_fallback": False}
    if not detected_values:
        return {"count": len(fact_rows), "used_fallback": True}
    return {"count": sum(1 for flag in detected_values if flag), "used_fallback": False}


def _extract_validation_flag(metadata: dict[str, Any]) -> bool | None:
    for key in (
        "locally_validated",
        "local_validation_passed",
        "validation_passed",
        "deterministic_validation_passed",
        "locally_valid",
    ):
        if key not in metadata:
            continue
        return _coerce_bool(metadata.get(key))

    for key in ("validation", "local_validation", "deterministic_validation"):
        value = metadata.get(key)
        if not isinstance(value, dict):
            continue
        for nested_key in ("passed", "valid", "ok", "is_valid"):
            if nested_key in value:
                return _coerce_bool(value.get(nested_key))

    return None


def _extract_report_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    for key in ("verification_report", "report", "verification"):
        candidate = _coerce_mapping(metadata.get(key))
        if candidate:
            return candidate
    if any(key in metadata for key in ("publication_risk", "warnings", "weak_data_notes")):
        return metadata
    return {}


def _infer_publication_risk(
    candidate_count: int,
    verified_count: int,
    rejected_count: int,
    stale_count: int,
) -> str:
    if candidate_count == 0 or verified_count == 0 or rejected_count > 0:
        return "high"
    if stale_count > 0:
        return "medium"
    return "low"


def _derive_weak_data_notes(
    used_local_validation_fallback: bool,
    rejected_facts: list[dict[str, Any]],
    stale_facts: list[dict[str, Any]],
) -> str:
    notes = []
    if used_local_validation_fallback:
        notes.append(
            "Locally validated count was inferred from candidate facts because no validation marker was found in fact metadata."
        )
    if rejected_facts:
        notes.append(f"{len(rejected_facts)} fact(s) were rejected by the verifier.")
    if stale_facts:
        notes.append(
            f"{len(stale_facts)} fact(s) rely on observations at least {STALE_FACT_THRESHOLD_MONTHS} months old."
        )
    return " ".join(notes)


def _write_output(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _coerce_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _coerce_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return [value]
        if isinstance(parsed, list):
            return parsed
        return [value]
    return [value]


def _normalize_fact_ids(value: Any) -> list[int]:
    fact_ids: list[int] = []
    for item in _coerce_list(value):
        fact_id = _coerce_int(item)
        if fact_id is None or fact_id in fact_ids:
            continue
        fact_ids.append(fact_id)
    return fact_ids


def _normalize_text(value: Any, allow_placeholder: bool = True) -> str:
    text = _stringify(value).strip()
    if not text and allow_placeholder:
        return PLACEHOLDER_TEXT
    if not text:
        return ""
    return text


def _normalize_freeform(value: Any, default: str) -> str:
    if isinstance(value, list):
        parts = [_normalize_text(item, allow_placeholder=False) for item in value]
        text = "; ".join(part for part in parts if part)
    else:
        text = _normalize_text(value, allow_placeholder=False)
    return text or default


def _normalize_risk(value: Any) -> str:
    text = _normalize_text(value, allow_placeholder=False).lower()
    return text if text in {"low", "medium", "high"} else ""


def _format_fact_ids(fact_ids: list[int]) -> str:
    return ", ".join(str(fact_id) for fact_id in fact_ids)


def _months_between(start_date: date, end_date: date) -> int:
    months = (end_date.year - start_date.year) * 12 + (end_date.month - start_date.month)
    if end_date.day < start_date.day:
        months -= 1
    return max(months, 0)


def _coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1"}:
            return True
        if lowered in {"false", "no", "0"}:
            return False
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
    return None


def _coerce_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return ""


def _first_non_empty(*values: str) -> str:
    for value in values:
        if value:
            return value
    return ""


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    output = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        output.append(value)
    return output
