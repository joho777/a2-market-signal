"""Fetch structured housing metrics from the FRED API into extracted_facts."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import requests
import yaml

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # pragma: no cover - local fallback for bare environments.
    def load_dotenv():
        return False

from app.db.connection import get_cursor
from app.utils.logging import get_logger

load_dotenv()

LOGGER = get_logger("fred_scraper")

USER_AGENT = "A2MarketSignal/0.1 (+contact: joho777@github)"
REQUEST_TIMEOUT_SECONDS = 30
SOURCE_NAME = "fred_ann_arbor_housing"
SERIES_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"
SERIES_PAGE_URL = "https://fred.stlouisfed.org/series/{series_id}"
CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "fred_series.yaml"


@dataclass(frozen=True)
class FredSeriesConfig:
    series_id: str
    metric_name: str
    metric_unit: str
    geography: str


def load_series_config(path: Path = CONFIG_PATH) -> list[FredSeriesConfig]:
    if not path.exists():
        raise FileNotFoundError(f"FRED series config not found at {path}")

    with path.open() as handle:
        data = yaml.safe_load(handle) or {}

    series_entries = data.get("series") or []
    if not isinstance(series_entries, list):
        raise ValueError("Top-level 'series' must be a list.")

    configs: list[FredSeriesConfig] = []
    for index, entry in enumerate(series_entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Series #{index} is not a mapping: {entry!r}")

        missing = [
            field
            for field in ("id", "metric_name", "metric_unit", "geography")
            if not entry.get(field)
        ]
        if missing:
            raise ValueError(f"Series #{index} missing required fields: {', '.join(missing)}")

        configs.append(
            FredSeriesConfig(
                series_id=str(entry["id"]).strip(),
                metric_name=str(entry["metric_name"]).strip(),
                metric_unit=str(entry["metric_unit"]).strip(),
                geography=str(entry["geography"]).strip(),
            )
        )

    return configs


def get_source_id(source_name: str = SOURCE_NAME) -> int:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id
            FROM sources
            WHERE name = %s
              AND enabled = TRUE
            LIMIT 1
            """,
            (source_name,),
        )
        row = cur.fetchone()

    if not row:
        raise ValueError(f"Enabled source not found for name='{source_name}'")

    return int(row[0])


def build_headers() -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }


def fetch_latest_observation(
    session: requests.Session,
    api_key: str,
    series_id: str,
) -> tuple[dict, str]:
    response = session.get(
        SERIES_OBSERVATIONS_URL,
        params={
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "sort_order": "desc",
            "limit": 1,
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("error_code"):
        raise ValueError(
            f"FRED API error for series '{series_id}': {payload.get('error_message', payload['error_code'])}"
        )
    observations = payload.get("observations") or []
    if not observations:
        raise ValueError(f"No observations returned for series '{series_id}'")
    return observations[0], response.url


def parse_observation_date(raw_value: str) -> date:
    return date.fromisoformat(raw_value)


def parse_metric_value(raw_value: str, series_id: str) -> Decimal:
    try:
        return Decimal(raw_value)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric value '{raw_value}' for series '{series_id}'") from exc


def compute_metadata_hash(source_url: str, observation: dict) -> str:
    raw_value = f"{source_url}\n{observation.get('date', '').strip()} {observation.get('value', '').strip()}"
    normalized = " ".join(raw_value.split()).strip()
    return hashlib.sha256(f"{source_url}\n{normalized}".encode("utf-8")).hexdigest()


def fact_exists(source_id: int, metric_name: str, observation_date: date) -> bool:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT 1
            FROM extracted_facts
            WHERE source_id = %s
              AND metric_name = %s
              AND observation_date = %s
            LIMIT 1
            """,
            (source_id, metric_name, observation_date),
        )
        return cur.fetchone() is not None


def insert_fact(
    source_id: int,
    config: FredSeriesConfig,
    source_url: str,
    metric_value: Decimal,
    observation_date: date,
    source_quote: str,
    observation: dict,
    request_url: str,
) -> None:
    metadata = {
        "series_id": config.series_id,
        "request_url": request_url,
        "series_page_url": source_url,
        "fetched_observation": observation,
        "content_hash": compute_metadata_hash(source_url, observation),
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
                NULL,
                %s,
                %s,
                'numeric_metric',
                %s,
                %s,
                %s,
                %s,
                %s,
                NULL,
                %s,
                TRUE,
                1.0,
                'fred-api',
                NOW(),
                %s::jsonb
            )
            """,
            (
                source_id,
                source_url,
                config.geography,
                config.metric_name,
                metric_value,
                config.metric_unit,
                observation_date,
                source_quote,
                json_dumps(metadata),
            ),
        )


def json_dumps(payload: dict) -> str:
    import json

    return json.dumps(payload, sort_keys=True, default=str)


def process_series(
    session: requests.Session,
    api_key: str,
    source_id: int,
    config: FredSeriesConfig,
) -> str:
    observation, request_url = fetch_latest_observation(session, api_key, config.series_id)
    raw_value = str(observation.get("value", "")).strip()
    if raw_value == ".":
        LOGGER.warning("Skipping series %s because latest value is '.'", config.series_id)
        return "skipped"

    raw_date = str(observation.get("date", "")).strip()
    if not raw_date:
        raise ValueError(f"Observation date missing for series '{config.series_id}'")

    observation_date = parse_observation_date(raw_date)
    if fact_exists(source_id, config.metric_name, observation_date):
        LOGGER.info(
            "Skipping existing fact for metric=%s observation_date=%s",
            config.metric_name,
            observation_date,
        )
        return "skipped"

    metric_value = parse_metric_value(raw_value, config.series_id)
    source_url = SERIES_PAGE_URL.format(series_id=config.series_id)
    insert_fact(
        source_id=source_id,
        config=config,
        source_url=source_url,
        metric_value=metric_value,
        observation_date=observation_date,
        source_quote=raw_value,
        observation=observation,
        request_url=request_url,
    )
    LOGGER.info(
        "Inserted FRED fact metric=%s value=%s date=%s series_id=%s",
        config.metric_name,
        metric_value,
        observation_date,
        config.series_id,
    )
    return "ok"


def main() -> dict:
    api_key = os.getenv("FRED_API_KEY", "").strip()
    if not api_key or api_key == "PLACEHOLDER":
        LOGGER.error("FRED_API_KEY missing or placeholder.")
        return {"status": "failed", "message": "FRED_API_KEY missing"}

    try:
        series_configs = load_series_config()
        source_id = get_source_id()
    except Exception as exc:
        LOGGER.exception("Failed to initialize fred scraper")
        return {
            "status": "failed",
            "message": str(exc),
            "count_ok": 0,
            "count_skipped": 0,
            "count_failed": 0,
        }

    results = {"count_ok": 0, "count_skipped": 0, "count_failed": 0}
    session = requests.Session()
    session.headers.update(build_headers())

    try:
        for config in series_configs:
            try:
                outcome = process_series(session, api_key, source_id, config)
            except Exception:
                results["count_failed"] += 1
                LOGGER.exception("Failed to process FRED series %s", config.series_id)
                continue

            if outcome == "ok":
                results["count_ok"] += 1
            else:
                results["count_skipped"] += 1
    finally:
        session.close()

    status = "success" if results["count_failed"] == 0 else "partial_success"
    message = (
        "FRED scrape completed: "
        f"ok={results['count_ok']} skipped={results['count_skipped']} failed={results['count_failed']}"
    )
    summary = {"status": status, "message": message, **results}
    LOGGER.info(message)
    print(message)
    return summary


if __name__ == "__main__":
    result = main()
    if result.get("status") == "failed":
        print(result.get("message", "fred_scraper failed"))
