from __future__ import annotations

import json
import os
import re
import sys
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

from app.db.connection import get_cursor
from app.utils.logging import get_logger


LOGGER = get_logger("fixtures")

FIXTURE_DATA_PATH = Path(__file__).resolve().parents[2] / "data" / "fixtures" / "raw_documents.json"
FIXTURE_SOURCE_NAME = "fixture_source"
FIXTURE_SOURCE_URL = "https://fixtures.a2-market-signal.local/raw_documents"
FIXTURE_MODEL_NAME = "fixture_loader"


def is_fixture_mode() -> bool:
    """Returns True if A2_FIXTURE_MODE=true in env or --use-fixtures CLI flag was passed."""
    env_value = os.getenv("A2_FIXTURE_MODE")
    env_enabled = bool(env_value and env_value.strip().lower() in {"1", "true", "yes", "on"})
    cli_enabled = "--use-fixtures" in sys.argv[1:]
    return env_enabled or cli_enabled


def _normalize_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _content_hash(url: str, raw_text: str | None) -> str:
    normalized_text = _normalize_text(raw_text)
    return sha256(f"{url}\n{normalized_text}".encode("utf-8")).hexdigest()


def _parse_date(raw_value: Any) -> date | None:
    if raw_value in (None, "", "null"):
        return None
    return date.fromisoformat(str(raw_value))


def _parse_numeric(raw_value: Any) -> Decimal | None:
    if raw_value in (None, "", "null"):
        return None
    return Decimal(str(raw_value))


def _load_fixture_documents() -> list[dict[str, Any]]:
    with FIXTURE_DATA_PATH.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, list):
        raise ValueError("Fixture file root must be a list.")
    return payload


def _ensure_fixture_source() -> int:
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO sources (
                name,
                source_type,
                region,
                category,
                url,
                enabled,
                requires_browser,
                notes,
                updated_at
            )
            VALUES (%s, %s, %s, %s, %s, FALSE, FALSE, %s, NOW())
            ON CONFLICT (name) DO UPDATE SET
                source_type = EXCLUDED.source_type,
                region = EXCLUDED.region,
                category = EXCLUDED.category,
                url = EXCLUDED.url,
                enabled = EXCLUDED.enabled,
                requires_browser = EXCLUDED.requires_browser,
                notes = EXCLUDED.notes,
                updated_at = NOW()
            RETURNING id
            """,
            (
                FIXTURE_SOURCE_NAME,
                "fixture",
                "ann_arbor",
                "local_news",
                FIXTURE_SOURCE_URL,
                "Synthetic fixture source used for dry-run pipeline integration testing.",
            ),
        )
        row = cur.fetchone()
    return int(row[0])


def _upsert_raw_document(source_id: int, document: dict[str, Any]) -> tuple[int, bool]:
    url = str(document["url"]).strip()
    raw_text = document.get("raw_text") or ""
    content_hash = _content_hash(url, raw_text)
    metadata = {
        "fixture": True,
        "fixture_source_name": document.get("source_name"),
        "fixture_category": document.get("category"),
    }

    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO raw_documents (
                source_id,
                url,
                title,
                raw_text,
                raw_html,
                raw_file_path,
                content_hash,
                status_code,
                content_type,
                metadata
            )
            VALUES (%s, %s, %s, %s, NULL, NULL, %s, %s, %s, %s::jsonb)
            ON CONFLICT (content_hash) DO NOTHING
            RETURNING id
            """,
            (
                source_id,
                url,
                document.get("title"),
                raw_text,
                content_hash,
                200,
                "text/plain",
                json.dumps(metadata, sort_keys=True),
            ),
        )
        row = cur.fetchone()
        if row:
            return int(row[0]), True

    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id
            FROM raw_documents
            WHERE content_hash = %s
            """,
            (content_hash,),
        )
        row = cur.fetchone()

    if not row:
        raise ValueError(f"Fixture raw_document upsert lookup failed for {url}")

    return int(row[0]), False


def _fixture_fact_exists(
    raw_document_id: int,
    metric_name: str | None,
    source_quote: str,
    observation_date: date | None,
) -> bool:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT 1
            FROM extracted_facts
            WHERE raw_document_id = %s
              AND COALESCE(metric_name, '') = COALESCE(%s, '')
              AND COALESCE(source_quote, '') = %s
              AND observation_date IS NOT DISTINCT FROM %s
            LIMIT 1
            """,
            (raw_document_id, metric_name, source_quote, observation_date),
        )
        return cur.fetchone() is not None


def _insert_fixture_fact(
    raw_document_id: int,
    source_id: int,
    document: dict[str, Any],
    fact: dict[str, Any],
) -> bool:
    source_quote = str(fact["source_quote"]).strip()
    metric_name = fact.get("metric_name")
    observation_date = _parse_date(fact.get("observation_date"))
    if _fixture_fact_exists(raw_document_id, metric_name, source_quote, observation_date):
        return False

    metric_value = _parse_numeric(fact.get("metric_value"))
    effective_date = _parse_date(fact.get("effective_date")) or observation_date
    fact_type = fact.get("fact_type") or ("numeric_metric" if metric_value is not None else "event")
    geography = fact.get("geography") or document.get("geography") or "national"
    metadata = {
        "fixture": True,
        "category": fact.get("category") or document.get("category") or "local_news",
        "fact": fact.get("fact"),
        "fixture_source_name": document.get("source_name"),
    }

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
                raw_document_id,
                source_id,
                fact.get("source_url") or document["url"],
                fact_type,
                geography,
                metric_name,
                metric_value,
                fact.get("metric_unit"),
                observation_date,
                effective_date,
                source_quote,
                float(fact.get("confidence", 1.0)),
                FIXTURE_MODEL_NAME,
                json.dumps(metadata, sort_keys=True, default=str),
            ),
        )
    return True


def load_fixtures_into_db() -> dict:
    """Read data/fixtures/raw_documents.json and insert fixture rows into Postgres."""
    try:
        documents = _load_fixture_documents()
        source_id = _ensure_fixture_source()
    except Exception as exc:
        message = f"Failed to initialize fixtures: {exc}"
        LOGGER.exception(message)
        return {
            "status": "failed",
            "message": message,
            "count_inserted_docs": 0,
            "count_inserted_facts": 0,
        }

    count_inserted_docs = 0
    count_inserted_facts = 0

    for document in documents:
        try:
            raw_document_id, inserted_doc = _upsert_raw_document(source_id, document)
            if inserted_doc:
                count_inserted_docs += 1

            for fact in document.get("fixture_facts") or []:
                inserted_fact = _insert_fixture_fact(raw_document_id, source_id, document, fact)
                if inserted_fact:
                    count_inserted_facts += 1
        except Exception as exc:
            LOGGER.exception("Failed to load fixture document %s: %s", document.get("url"), exc)
            return {
                "status": "failed",
                "message": f"Failed to load fixture document {document.get('url')}: {exc}",
                "count_inserted_docs": count_inserted_docs,
                "count_inserted_facts": count_inserted_facts,
            }

    message = (
        f"Loaded fixtures: count_inserted_docs={count_inserted_docs} "
        f"count_inserted_facts={count_inserted_facts}"
    )
    LOGGER.info(message)
    return {
        "status": "success",
        "message": message,
        "count_inserted_docs": count_inserted_docs,
        "count_inserted_facts": count_inserted_facts,
    }
