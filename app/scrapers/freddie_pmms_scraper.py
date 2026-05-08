"""Freddie Mac PMMS scraper.

CSV-first scraper for the Freddie Mac Primary Mortgage Market Survey. It stores
the fetched document in ``raw_documents`` and upserts the latest weekly rates
into ``extracted_facts`` as structured facts.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import StringIO
from typing import Any
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from app.db.connection import get_cursor
from app.utils.logging import get_logger

LOGGER = get_logger("freddie_pmms_scraper")

SOURCE_NAME = "freddie_mac_pmms"
HTML_URL = "https://www.freddiemac.com/pmms"
CSV_URL = "https://www.freddiemac.com/pmms/docs/PMMS_history.csv"
USER_AGENT = "A2MarketSignal/0.1 (+contact: joho777@github)"
HTML_TIMEOUT = 30
CSV_TIMEOUT = 60
FACT_TYPE = "mortgage_rate"
GEOGRAPHY = "national"

HEADERS = {"User-Agent": USER_AGENT}
RATE_PATTERN = re.compile(r"([0-9]+(?:\.[0-9]+)?)%")
HTML_DATE_PATTERNS = (
    r"U\.S\. weekly mortgage rate averages as of\s+(\d{1,2}/\d{1,2}/\d{4})",
    r"averaged\s+[0-9]+(?:\.[0-9]+)?%\s+as of\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})",
)
HTML_RATE_PATTERNS = {
    "mortgage_rate_30yr_fixed": (
        r"30-year Fixed-Rate Mortgage\s+([0-9]+(?:\.[0-9]+)?)%",
        r"The 30-year fixed-rate mortgage averaged\s+([0-9]+(?:\.[0-9]+)?)%",
        r"The 30 year fixed rate mortgage averaged\s+([0-9]+(?:\.[0-9]+)?)%",
    ),
    "mortgage_rate_15yr_fixed": (
        r"15-year Fixed-Rate Mortgage\s+([0-9]+(?:\.[0-9]+)?)%",
        r"The 15-year fixed-rate mortgage averaged\s+([0-9]+(?:\.[0-9]+)?)%",
        r"The 15 year fixed rate mortgage averaged\s+([0-9]+(?:\.[0-9]+)?)%",
    ),
}

_ROBOTS_CACHE: dict[str, RobotFileParser] = {}


@dataclass(frozen=True)
class ParsedRate:
    metric_name: str
    metric_value: Decimal
    source_quote: str


@dataclass(frozen=True)
class ParsedDocument:
    fetch_url: str
    title: str
    raw_text: str
    raw_html: str
    content_type: str | None
    status_code: int
    observation_date: date
    model_name: str
    rates: list[ParsedRate]
    metadata: dict[str, Any]


def _collapse_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _get_robots_parser(url: str) -> RobotFileParser:
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    cached = _ROBOTS_CACHE.get(robots_url)
    if cached is not None:
        return cached

    response = requests.get(robots_url, headers=HEADERS, timeout=HTML_TIMEOUT)
    response.raise_for_status()

    parser = RobotFileParser()
    parser.set_url(robots_url)
    parser.parse(response.text.splitlines())
    _ROBOTS_CACHE[robots_url] = parser
    return parser


def _assert_fetch_allowed(url: str) -> None:
    parser = _get_robots_parser(url)
    if not parser.can_fetch(USER_AGENT, url):
        raise RuntimeError(f"robots.txt disallows fetch for {url}")


def _request(url: str, timeout: int) -> requests.Response:
    _assert_fetch_allowed(url)
    response = requests.get(url, headers=HEADERS, timeout=timeout)
    return response


def _parse_rate(value: str | None) -> Decimal | None:
    text = (value or "").strip().replace("%", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _parse_date(value: str) -> date:
    text = value.strip()
    for fmt in ("%m/%d/%Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unsupported date format: {value!r}")


def _build_source_quote(rate: Decimal, observation_date: date) -> str:
    return f"{rate}% (PMMS week of {observation_date.isoformat()})"


def _build_content_hash(document: ParsedDocument) -> str:
    rates_text = " ".join(f"{rate.metric_name}:{rate.metric_value}" for rate in document.rates)
    normalized_text = _collapse_whitespace(f"{document.observation_date.isoformat()} {rates_text}")
    payload = f"{document.fetch_url}\n{normalized_text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _extract_latest_csv_row(csv_text: str) -> tuple[date, dict[str, str]]:
    reader = csv.DictReader(StringIO(csv_text))
    latest_row: dict[str, str] | None = None
    latest_date: date | None = None

    for row in reader:
        raw_date = (row.get("date") or "").strip()
        if not raw_date:
            continue
        try:
            row_date = _parse_date(raw_date)
        except ValueError:
            LOGGER.warning("Skipping CSV row with invalid date: %s", raw_date)
            continue

        if latest_date is None or row_date > latest_date:
            latest_date = row_date
            latest_row = row

    if latest_row is None or latest_date is None:
        raise ValueError("No valid PMMS rows found in CSV")

    return latest_date, latest_row


def _parse_csv_document(response: requests.Response) -> ParsedDocument:
    csv_text = response.text
    observation_date, latest_row = _extract_latest_csv_row(csv_text)

    rates: list[ParsedRate] = []

    rate_30 = _parse_rate(latest_row.get("pmms30"))
    if rate_30 is None:
        raise ValueError("Latest CSV row is missing pmms30")
    rates.append(
        ParsedRate(
            metric_name="mortgage_rate_30yr_fixed",
            metric_value=rate_30,
            source_quote=_build_source_quote(rate_30, observation_date),
        )
    )

    rate_15 = _parse_rate(latest_row.get("pmms15"))
    if rate_15 is not None:
        rates.append(
            ParsedRate(
                metric_name="mortgage_rate_15yr_fixed",
                metric_value=rate_15,
                source_quote=_build_source_quote(rate_15, observation_date),
            )
        )

    metadata = {
        "fetch_method": "csv",
        "observation_date": observation_date.isoformat(),
        "latest_row": latest_row,
    }
    return ParsedDocument(
        fetch_url=response.url,
        title=f"Freddie Mac PMMS CSV ({observation_date.isoformat()})",
        raw_text=_collapse_whitespace(csv_text),
        raw_html=csv_text,
        content_type=response.headers.get("Content-Type"),
        status_code=response.status_code,
        observation_date=observation_date,
        model_name="pmms-csv",
        rates=rates,
        metadata=metadata,
    )


def _extract_html_date(text: str) -> date:
    for pattern in HTML_DATE_PATTERNS:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return _parse_date(match.group(1))
    raise ValueError("Unable to find PMMS observation date in HTML")


def _extract_html_rate(text: str, patterns: tuple[str, ...]) -> Decimal | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return _parse_rate(match.group(1))
    return None


def _parse_html_document(response: requests.Response) -> ParsedDocument:
    LOGGER.warning("html parse fallback used")

    soup = BeautifulSoup(response.text, "html.parser")
    page_text = _collapse_whitespace(soup.get_text(" ", strip=True))
    observation_date = _extract_html_date(page_text)

    rates: list[ParsedRate] = []
    for metric_name, patterns in HTML_RATE_PATTERNS.items():
        rate = _extract_html_rate(page_text, patterns)
        if rate is None:
            continue
        rates.append(
            ParsedRate(
                metric_name=metric_name,
                metric_value=rate,
                source_quote=_build_source_quote(rate, observation_date),
            )
        )

    if not rates:
        meta_description = soup.find("meta", attrs={"name": "description"})
        if meta_description and meta_description.get("content"):
            rate_match = RATE_PATTERN.search(meta_description["content"])
            rate = _parse_rate(rate_match.group(1) if rate_match else None)
            if rate is not None:
                rates.append(
                    ParsedRate(
                        metric_name="mortgage_rate_30yr_fixed",
                        metric_value=rate,
                        source_quote=_build_source_quote(rate, observation_date),
                    )
                )

    if not rates:
        raise ValueError("Unable to find PMMS rates in HTML")

    title = _collapse_whitespace(soup.title.get_text()) if soup.title else "Freddie Mac PMMS"
    metadata = {
        "fetch_method": "html",
        "observation_date": observation_date.isoformat(),
        "fallback_used": True,
    }
    return ParsedDocument(
        fetch_url=response.url,
        title=title,
        raw_text=page_text,
        raw_html=response.text,
        content_type=response.headers.get("Content-Type"),
        status_code=response.status_code,
        observation_date=observation_date,
        model_name="pmms-html",
        rates=rates,
        metadata=metadata,
    )


def _lookup_source() -> tuple[int, str]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, url
            FROM sources
            WHERE name = %s
            """,
            (SOURCE_NAME,),
        )
        row = cur.fetchone()

    if row is None:
        raise ValueError(f"Source row not found for {SOURCE_NAME}")
    return int(row[0]), str(row[1])


def _store_raw_document(cur, source_id: int, document: ParsedDocument) -> int:
    content_hash = _build_content_hash(document)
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
            fetched_at,
            metadata
        )
        VALUES (%s, %s, %s, %s, %s, NULL, %s, %s, %s, NOW(), %s::jsonb)
        ON CONFLICT (content_hash) DO UPDATE SET
            source_id = EXCLUDED.source_id,
            url = EXCLUDED.url,
            title = EXCLUDED.title,
            raw_text = EXCLUDED.raw_text,
            raw_html = EXCLUDED.raw_html,
            status_code = EXCLUDED.status_code,
            content_type = EXCLUDED.content_type,
            fetched_at = NOW(),
            metadata = EXCLUDED.metadata
        RETURNING id
        """,
        (
            source_id,
            document.fetch_url,
            document.title,
            document.raw_text,
            document.raw_html,
            content_hash,
            document.status_code,
            document.content_type,
            json.dumps(document.metadata),
        ),
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError("Failed to store raw PMMS document")
    return int(row[0])


def _upsert_fact(
    cur,
    raw_document_id: int,
    source_id: int,
    source_url: str,
    observation_date: date,
    model_name: str,
    rate: ParsedRate,
) -> str:
    cur.execute(
        """
        SELECT id
        FROM extracted_facts
        WHERE source_id = %s
          AND metric_name = %s
          AND observation_date = %s
        """,
        (source_id, rate.metric_name, observation_date),
    )
    row = cur.fetchone()
    metadata = json.dumps({"structured_source": "freddie_mac_pmms"})

    if row is None:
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
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, TRUE, %s, %s, NOW(), %s::jsonb)
            """,
            (
                raw_document_id,
                source_id,
                source_url,
                FACT_TYPE,
                GEOGRAPHY,
                rate.metric_name,
                rate.metric_value,
                "percent",
                observation_date,
                rate.source_quote,
                1.0,
                model_name,
                metadata,
            ),
        )
        return "inserted"

    cur.execute(
        """
        UPDATE extracted_facts
        SET
            raw_document_id = %s,
            source_url = %s,
            fact_type = %s,
            geography = %s,
            metric_value = %s,
            metric_unit = %s,
            effective_date = NULL,
            source_quote = %s,
            is_structured = TRUE,
            confidence = %s,
            model_name = %s,
            extracted_at = NOW(),
            metadata = %s::jsonb
        WHERE id = %s
        """,
        (
            raw_document_id,
            source_url,
            FACT_TYPE,
            GEOGRAPHY,
            rate.metric_value,
            "percent",
            rate.source_quote,
            1.0,
            model_name,
            metadata,
            row[0],
        ),
    )
    return "updated"


def _fetch_primary_or_fallback() -> ParsedDocument:
    csv_error: Exception | None = None
    try:
        response = _request(CSV_URL, CSV_TIMEOUT)
        if response.status_code == 200:
            return _parse_csv_document(response)
        csv_error = RuntimeError(f"CSV request returned HTTP {response.status_code}")
    except Exception as exc:
        csv_error = exc

    LOGGER.warning("CSV fetch or parse failed; falling back to HTML: %s", csv_error)

    response = _request(HTML_URL, HTML_TIMEOUT)
    if response.status_code != 200:
        raise RuntimeError(f"HTML request returned HTTP {response.status_code}")
    return _parse_html_document(response)


def main() -> dict[str, Any]:
    count_ok = 0
    count_fail = 0

    try:
        source_id, source_url = _lookup_source()
        document = _fetch_primary_or_fallback()
        if not document.rates:
            raise ValueError("Parsed PMMS document did not contain any rates")

        with get_cursor() as cur:
            raw_document_id = _store_raw_document(cur, source_id, document)
            actions = [
                _upsert_fact(
                    cur=cur,
                    raw_document_id=raw_document_id,
                    source_id=source_id,
                    source_url=document.fetch_url or source_url,
                    observation_date=document.observation_date,
                    model_name=document.model_name,
                    rate=rate,
                )
                for rate in document.rates
            ]

        count_ok = len(actions)
        message = (
            f"Stored PMMS snapshot for {document.observation_date.isoformat()} "
            f"with {count_ok} fact(s) via {document.model_name}"
        )
        LOGGER.info(message)
        return {
            "status": "success",
            "message": message,
            "count_ok": count_ok,
            "count_fail": count_fail,
        }
    except Exception as exc:
        count_fail = 1
        message = f"Failed to scrape Freddie Mac PMMS: {exc}"
        LOGGER.exception(message)
        return {
            "status": "failed",
            "message": message,
            "count_ok": count_ok,
            "count_fail": count_fail,
        }


if __name__ == "__main__":
    result = main()
    print(json.dumps(result, default=str))
    sys.exit(0 if result["status"] == "success" else 1)
