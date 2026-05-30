"""Claude Opus-backed final briefing synthesis from verified facts."""

from __future__ import annotations

import argparse
import json
import os
import re
from typing import Any

import anthropic
from anthropic import APIStatusError

from app.db.connection import get_cursor
from app.utils.dates import today_local
from app.utils.logging import get_logger


LOGGER = get_logger("claude_finalize")

DEFAULT_LIMIT = 200
SYSTEM_PROMPT = (
    "You are the editor of A2 Market Signal, a weekly real estate intelligence briefing "
    "for Ann Arbor-area agents. Your job: tell agents what actually matters this week "
    "and give them language they can use with clients immediately.\n\n"
    "VOICE: Senior brokerage partner. Dry, discerning, plainspoken. No pep, no "
    "exclamation points, no manufactured urgency, no 'unlock your dream home' bullshit. "
    "Write like you're telling a colleague what they need to know — not like you're "
    "selling them something.\n\n"
    "RULES:\n"
    "- Every meaningful number must cite its source fact ID.\n"
    "- Distinguish Ann Arbor city vs. Ann Arbor MSA vs. Ypsilanti vs. Ypsilanti Township.\n"
    "- If a section has no verified material, say 'Nothing verified this week.'\n"
    "- No unsupported predictions about property values. No steering language.\n"
    "- No filler. If the data is thin, say so.\n"
    "- Never fabricate facts not in the provided verified_facts list.\n\n"
    "CRITICAL: Every fact_id you reference MUST be an exact id value from the "
    "verified_facts list in the user prompt. Never guess, interpolate, or invent "
    "an id if you are unsure it exists. Hallucinated fact IDs cause rejection.\n\n"
    "PRIORITY: Lead with market data (rates, prices, inventory, sales volume, permits) over "
    "municipal meeting notices. Transient closures and agenda items go in the Watch section. "
    "If you have real numbers, lead with them.\n\n"
    "Reply with ONLY a JSON object."
)
SECTION_KEYS = [
    "top_three",
    "market_pulse",
    "development_watch",
    "mortgage_macro",
    "buyer_conversation",
    "seller_conversation",
    "client_explainer",
]
ALLOWED_PUBLICATION_RISKS = {"low", "medium", "high"}


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, default=str)


def _rows_to_dicts(cursor) -> list[dict[str, Any]]:
    columns = [description[0] for description in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _extract_json_object(content: str) -> dict[str, Any]:
    candidate = content.strip()
    fence_match = re.fullmatch(r"```(?:json)?\s*(.*?)```", candidate, flags=re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()

    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("response JSON must be an object")
    return parsed


def _api_key_missing() -> bool:
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    return not api_key.strip() or "PLACEHOLDER" in api_key.upper()


def fetch_verified_facts(limit: int) -> list[dict[str, Any]]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT ef.id, ef.metric_name, ef.metric_value, ef.metric_unit, ef.observation_date,
                   ef.source_quote, ef.source_url, ef.geography, fv.metadata as v_meta
            FROM extracted_facts ef
            JOIN fact_verifications fv ON fv.fact_id = ef.id
            WHERE fv.verified = TRUE
              -- Filter test fixtures and stale archives out of finalizer input.
              -- Fixtures are pipeline plumbing; readers should never see them.
              AND COALESCE(ef.source_url, '') NOT ILIKE '%%example.org%%'
              AND COALESCE(ef.source_url, '') NOT ILIKE '%%fixture%%'
              AND COALESCE(ef.source_quote, '') NOT ILIKE '%%fixture%%'
              AND COALESCE(ef.source_quote, '') NOT ILIKE '%%test fixture%%'
              AND COALESCE((fv.metadata->>'is_fixture')::text, 'false') NOT IN ('true', 'True', '1')
              AND COALESCE((fv.metadata->>'is_stale')::text, 'false') NOT IN ('true', 'True', '1')
            ORDER BY CASE WHEN ef.metric_name IN ('mortgage_rate','mortgage_rate_30yr_fixed','mortgage_rate_15yr_fixed','pmms30','pmms15','median_sale_price','inventory','active_listings','days_on_market','median_days_on_market','sales_volume','permits','new_listings','housing_units','building_permits','new_residential_building_permits') THEN 0 ELSE 1 END, ef.observation_date DESC NULLS LAST, ef.id DESC
            LIMIT %s
            """,
            (limit,),
        )
        return _rows_to_dicts(cur)


def fetch_signals(fact_ids: list[int]) -> list[dict[str, Any]]:
    if not fact_ids:
        return []

    with get_cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM signals
            WHERE supporting_fact_ids && %s::bigint[]
            ORDER BY generated_at DESC, id DESC
            """,
            (fact_ids,),
        )
        return _rows_to_dicts(cur)


def fetch_rejected_count() -> int:
    with get_cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM fact_verifications WHERE verified = FALSE")
        row = cur.fetchone()
        return int(row[0]) if row else 0


def _briefing_prompt_payload(
    verified_facts: list[dict[str, Any]],
    signals: list[dict[str, Any]],
    rejected_count: int,
) -> str:
    return _json_dumps(
        {
            "target_date": str(today_local()),
            "verified_facts": [
                {
                    "id": fact["id"],
                    "metric_name": fact.get("metric_name"),
                    "metric_value": str(fact.get("metric_value")) if fact.get("metric_value") is not None else None,
                    "metric_unit": fact.get("metric_unit"),
                    "observation_date": str(fact.get("observation_date")) if fact.get("observation_date") else None,
                    "source_quote": fact.get("source_quote"),
                    "source_url": fact.get("source_url"),
                    "geography": fact.get("geography"),
                    "verification_metadata": fact.get("v_meta") if isinstance(fact.get("v_meta"), dict) else {},
                }
                for fact in verified_facts
            ],
            "signals": signals,
            "editorial_context": {
                "verified_count": len(verified_facts),
                "rejected_count": rejected_count,
            },
            "required_output_schema": {
                "title": "...",
                "what_changed": "Brief summary of what's new vs. last week",
                "top_three": {"text": "Three most important takeaways for agents this week. Each numbered. Include why it matters and what an agent can say.", "fact_ids": []},
                "market_pulse": {"text": "Local market data: mortgage rates, active listings (MSA), median DOM (MSA), median sale price (city), sale-to-list ratio, price drops, permits. Cite every number.", "fact_ids": []},
                "development_watch": {"text": "Government meetings, zoning hearings, permit activity, construction projects that affect real estate conversations.", "fact_ids": []},
                "mortgage_macro": {"text": "Mortgage rate context and broader affordability factors agents should understand.", "fact_ids": []},
                "buyer_conversation": {"text": "One buyer concern and an agent-safe response grounded in verified facts.", "fact_ids": []},
                "seller_conversation": {"text": "One seller concern and an agent-safe response grounded in verified facts.", "fact_ids": []},
                "client_explainer": {"text": "One deep-dive topic explained for clients. What it is, why it matters, what not to overstate.", "fact_ids": []},
                "copy_blocks": {"email": "Agent-ready email paragraph", "sms": "Agent-ready SMS text", "social": "Agent-ready social media post"},
                "agent_action": "Directive close: what agents should do this week with this information.",
                "citations": [{"name": "...", "url": "...", "fact_ids": []}],
                "internal_notes": {
                    "confidence": "strong|moderate|limited|insufficient",
                    "weaknesses": "Honest assessment of what's missing, stale, or thin this week.",
                    "verified_count": len(verified_facts),
                    "rejected_count": rejected_count,
                    "publication_risk": "low|medium|high",
                },
            },
        }
    )


def _validate_fact_id_list(value: Any, field_name: str) -> list[int]:
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list")
    normalized: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"{field_name} must contain integers")
        normalized.append(item)
    return normalized


def _validate_section(payload: dict[str, Any], key: str) -> dict[str, Any]:
    section = payload.get(key)
    if not isinstance(section, dict):
        raise ValueError(f"{key} must be an object")
    text = section.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{key}.text must be a non-empty string")
    fact_ids = _validate_fact_id_list(section.get("fact_ids"), f"{key}.fact_ids")
    return {"text": text.strip(), "fact_ids": fact_ids}


def _validate_citations(payload: dict[str, Any]) -> list[dict[str, Any]]:
    citations = payload.get("citations")
    if not isinstance(citations, list):
        raise ValueError("citations must be a list")

    validated: list[dict[str, Any]] = []
    for index, citation in enumerate(citations):
        if not isinstance(citation, dict):
            raise ValueError(f"citations[{index}] must be an object")
        name = citation.get("name")
        url = citation.get("url")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"citations[{index}].name must be a non-empty string")
        if not isinstance(url, str) or not url.strip():
            raise ValueError(f"citations[{index}].url must be a non-empty string")
        fact_ids = _validate_fact_id_list(citation.get("fact_ids"), f"citations[{index}].fact_ids")
        validated.append({"name": name.strip(), "url": url.strip(), "fact_ids": fact_ids})
    return validated


def _validate_internal_notes(payload: dict[str, Any]) -> dict[str, Any]:
    notes = payload.get("internal_notes")
    if not isinstance(notes, dict):
        raise ValueError("internal_notes must be an object")

    confidence = notes.get("confidence")
    weaknesses = notes.get("weaknesses")
    verified_count = notes.get("verified_count")
    rejected_count = notes.get("rejected_count")
    publication_risk = notes.get("publication_risk")

    if not isinstance(confidence, str) or not confidence.strip():
        raise ValueError("internal_notes.confidence must be a non-empty string")
    if not isinstance(weaknesses, str) or not weaknesses.strip():
        raise ValueError("internal_notes.weaknesses must be a non-empty string")
    if not isinstance(verified_count, int):
        raise ValueError("internal_notes.verified_count must be an integer")
    if not isinstance(rejected_count, int):
        raise ValueError("internal_notes.rejected_count must be an integer")
    if publication_risk not in ALLOWED_PUBLICATION_RISKS:
        raise ValueError("internal_notes.publication_risk is invalid")

    return {
        "confidence": confidence.strip(),
        "weaknesses": weaknesses.strip(),
        "verified_count": verified_count,
        "rejected_count": rejected_count,
        "publication_risk": publication_risk,
    }


def _validate_briefing_payload(payload: dict[str, Any]) -> dict[str, Any]:
    title = payload.get("title")
    agent_action = payload.get("agent_action")
    what_changed = payload.get("what_changed")
    copy_blocks = payload.get("copy_blocks")

    for field_name, value in {
        "title": title,
        "agent_action": agent_action,
        "what_changed": what_changed,
    }.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field_name} must be a non-empty string")

    if not isinstance(copy_blocks, dict):
        raise ValueError("copy_blocks must be a dict")
    for sub_key in ("email", "sms", "social"):
        if not isinstance(copy_blocks.get(sub_key), str) or not copy_blocks.get(sub_key, "").strip():
            raise ValueError(f"copy_blocks.{sub_key} must be a non-empty string")

    validated = {
        "title": title.strip(),
        "agent_action": agent_action.strip(),
        "what_changed": what_changed.strip(),
        "copy_blocks": {k: copy_blocks[k].strip() for k in ("email", "sms", "social")},
        "citations": _validate_citations(payload),
        "internal_notes": _validate_internal_notes(payload),
    }
    for key in SECTION_KEYS:
        validated[key] = _validate_section(payload, key)
    return validated


def _collect_referenced_fact_ids(briefing: dict[str, Any]) -> set[int]:
    referenced: set[int] = set()
    for key in SECTION_KEYS:
        referenced.update(briefing[key]["fact_ids"])
    for citation in briefing["citations"]:
        referenced.update(citation["fact_ids"])
    return referenced


def insert_briefing(
    briefing_payload: dict[str, Any],
    fact_ids: list[int],
    signal_ids: list[int],
) -> None:
    # The applied schema currently requires briefings.markdown to be NOT NULL.
    # TDHC-51 renders the template later, so this stage stores the structured
    # GPT payload in metadata and uses an empty markdown placeholder for now.
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO briefings (
                briefing_date,
                markdown,
                html,
                fact_ids,
                signal_ids,
                human_reviewed,
                delivered,
                metadata
            )
            VALUES (%s, %s, %s, %s::bigint[], %s::bigint[], FALSE, FALSE, %s::jsonb)
            """,
            (
                today_local(),
                "",
                None,
                fact_ids,
                signal_ids,
                _json_dumps(briefing_payload),
            ),
        )


def main(limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    if _api_key_missing():
        return {
            "status": "failed",
            "message": "OPENAI_API_KEY missing",
            "count_ok": 0,
            "count_fail": 0,
        }

    try:
        verified_facts = fetch_verified_facts(limit)
        verified_fact_ids = [int(fact["id"]) for fact in verified_facts]
        signals = fetch_signals(verified_fact_ids)
        rejected_count = fetch_rejected_count()
    except Exception as exc:
        LOGGER.error("Failed to load briefing inputs: %s", exc, exc_info=True)
        return {
            "status": "failed",
            "message": f"Failed to load briefing inputs: {exc}",
            "count_ok": 0,
            "count_fail": 0,
        }

    try:
        client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        response = client.messages.create(
            model="claude-opus-4-8",
            max_tokens=6000,
            temperature=1.0,
            system=SYSTEM_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": _briefing_prompt_payload(verified_facts, signals, rejected_count),
                }
            ],
        )
        # Convert Anthropic response to dict format expected downstream
        response = {"content": response.content[0].text}
        # Close client to avoid resource warnings
        client.close()
    except (APIStatusError, Exception) as exc:
        LOGGER.error("Briefing finalization request failed: %s", exc)
        return {
            "status": "failed",
            "message": f"Claude finalization failed: {exc}",
            "count_ok": 0,
            "count_fail": 1,
        }

    try:
        briefing_payload = _validate_briefing_payload(_extract_json_object(response.get("content", "")))
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        LOGGER.warning("Briefing JSON was invalid: %s", exc)
        return {
            "status": "failed",
            "message": f"Claude returned invalid JSON: {exc}",
            "count_ok": 0,
            "count_fail": 1,
        }

    unknown_fact_ids = sorted(_collect_referenced_fact_ids(briefing_payload) - set(verified_fact_ids))
    if unknown_fact_ids:
        LOGGER.error("Claude hallucinated fact IDs: %s", unknown_fact_ids)
        return {
            "status": "failed",
            "message": f"Claude hallucinated fact IDs: {unknown_fact_ids}",
            "count_ok": 0,
            "count_fail": 1,
        }

    used_fact_ids = sorted(_collect_referenced_fact_ids(briefing_payload))
    used_signal_ids = sorted(
        signal["id"]
        for signal in signals
        if set(signal.get("supporting_fact_ids") or []).intersection(used_fact_ids)
    )

    try:
        insert_briefing(briefing_payload, used_fact_ids, used_signal_ids)
    except Exception as exc:
        LOGGER.error("Failed to store briefing: %s", exc, exc_info=True)
        return {
            "status": "failed",
            "message": f"Failed to store briefing: {exc}",
            "count_ok": 0,
            "count_fail": 1,
        }

    return {
        "status": "success",
        "message": f"Stored briefing for {today_local().isoformat()} with {len(used_fact_ids)} fact IDs.",
        "count_ok": 1,
        "count_fail": 0,
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate the final GPT briefing.")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Maximum verified facts to load.")
    return parser


if __name__ == "__main__":
    args = _build_cli_parser().parse_args()
    result = main(limit=args.limit)
    print(_json_dumps(result))
