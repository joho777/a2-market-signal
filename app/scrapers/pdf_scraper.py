"""PDF scraper that downloads configured public PDFs into raw_documents.

CLI:
    python -m app.scrapers.pdf_scraper
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import pdfplumber
import requests
import yaml

from app.db.connection import get_cursor
from app.utils.dates import today_local
from app.utils.logging import get_logger

LOGGER = get_logger("pdf_scraper")

USER_AGENT = "A2MarketSignal/0.1 (+contact: joho777@github)"
REQUEST_HEADERS = {"User-Agent": USER_AGENT}
REQUEST_TIMEOUT = 60
CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "pdf_sources.yaml"
PDF_DIR = Path(__file__).resolve().parents[2] / "data" / "pdfs"


class PdfSourceValidationError(ValueError):
    """Raised when pdf_sources.yaml contains invalid data."""


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def load_pdf_sources(path: Path = CONFIG_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"pdf_sources.yaml not found at {path}")

    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    pdfs = data.get("pdfs") or []
    if not isinstance(pdfs, list):
        raise PdfSourceValidationError("Top-level 'pdfs' must be a list.")

    validated: list[dict[str, Any]] = []
    for idx, entry in enumerate(pdfs):
        if not isinstance(entry, dict):
            raise PdfSourceValidationError(f"PDF entry #{idx} is not a mapping: {entry!r}")
        for field in ("name", "url"):
            if not entry.get(field):
                raise PdfSourceValidationError(
                    f"PDF entry #{idx} ({entry.get('name', '<unnamed>')}) missing required field '{field}'."
                )
        validated.append(entry)

    return validated


def ensure_source(entry: dict[str, Any]) -> int:
    source_name = entry["name"]
    if not source_name.startswith("pdf_"):
        source_name = f"pdf_{slugify(source_name)}"

    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO sources (name, source_type, region, category, cadence, url, enabled, requires_browser, notes, updated_at)
            VALUES (%s, 'pdf', %s, %s, %s, %s, TRUE, FALSE, %s, NOW())
            ON CONFLICT (name) DO UPDATE SET
                source_type = EXCLUDED.source_type,
                region = EXCLUDED.region,
                category = EXCLUDED.category,
                cadence = EXCLUDED.cadence,
                url = EXCLUDED.url,
                enabled = EXCLUDED.enabled,
                requires_browser = EXCLUDED.requires_browser,
                notes = EXCLUDED.notes,
                updated_at = NOW()
            RETURNING id
            """,
            (
                source_name,
                entry.get("region"),
                entry.get("category"),
                entry.get("cadence"),
                entry["url"],
                entry.get("notes"),
            ),
        )
        row = cur.fetchone()

    if not row:
        raise RuntimeError(f"Failed to upsert source row for {source_name}")
    return int(row[0])


def download_pdf(url: str, destination: Path) -> int:
    destination.parent.mkdir(parents=True, exist_ok=True)

    with requests.get(
        url,
        stream=True,
        timeout=REQUEST_TIMEOUT,
        headers=REQUEST_HEADERS,
    ) as response:
        response.raise_for_status()
        with destination.open("wb") as fh:
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    fh.write(chunk)
        return response.status_code


def extract_text(path: Path) -> tuple[str, int]:
    with pdfplumber.open(path) as pdf:
        page_count = len(pdf.pages)
        text = "\n\n".join(page.extract_text() or "" for page in pdf.pages)
    return text, page_count


def build_content_hash(url: str, extracted_text: str) -> str:
    normalized_text = normalize_text(extracted_text)
    payload = f"{url}\n{normalized_text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def insert_raw_document(
    *,
    source_id: int,
    url: str,
    title: str,
    raw_text: str,
    raw_file_path: Path,
    content_hash: str,
    metadata: dict[str, Any],
    status_code: int,
) -> bool:
    metadata_json = json.dumps(metadata, sort_keys=True)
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
            VALUES (%s, %s, %s, %s, NULL, %s, %s, %s, 'application/pdf', %s::jsonb)
            ON CONFLICT (content_hash) DO NOTHING
            RETURNING id
            """,
            (
                source_id,
                url,
                title,
                raw_text,
                str(raw_file_path),
                content_hash,
                status_code,
                metadata_json,
            ),
        )
        return cur.fetchone() is not None


def process_pdf(entry: dict[str, Any]) -> str:
    source_id = ensure_source(entry)

    slug = slugify(entry["name"])
    filename = f"{slug}-{today_local().strftime('%Y%m%d')}.pdf"
    file_path = PDF_DIR / filename

    status_code = download_pdf(entry["url"], file_path)
    extracted_text, page_count = extract_text(file_path)

    if page_count > 1 and len(normalize_text(extracted_text)) < 100:
        LOGGER.info("TODO: consider camelot for tables in %s", filename)

    content_hash = build_content_hash(entry["url"], extracted_text)
    was_inserted = insert_raw_document(
        source_id=source_id,
        url=entry["url"],
        title=filename,
        raw_text=extracted_text,
        raw_file_path=file_path,
        content_hash=content_hash,
        status_code=status_code,
        metadata={
            "source_name": entry["name"],
            "region": entry.get("region"),
            "category": entry.get("category"),
            "cadence": entry.get("cadence"),
            "notes": entry.get("notes"),
            "page_count": page_count,
        },
    )
    return "inserted" if was_inserted else "duplicate"


def main() -> dict[str, Any]:
    count_ok = 0
    count_duplicate = 0
    count_failed = 0

    try:
        entries = load_pdf_sources()
    except Exception as exc:
        LOGGER.exception("Failed to load PDF source config")
        message = f"Failed to load PDF source config: {exc}"
        print(message, file=sys.stderr)
        return {
            "status": "failed",
            "message": message,
            "count_ok": 0,
            "count_duplicate": 0,
            "count_failed": 0,
        }

    LOGGER.info("Loaded %d PDF source entries from %s", len(entries), CONFIG_PATH)

    for entry in entries:
        try:
            result = process_pdf(entry)
            if result == "inserted":
                count_ok += 1
                LOGGER.info("Stored PDF for %s", entry["name"])
            else:
                count_duplicate += 1
                LOGGER.info("Skipped duplicate PDF for %s", entry["name"])
        except Exception:
            count_failed += 1
            LOGGER.exception("Failed to process PDF source %s", entry.get("name"))

    status = "success" if count_failed == 0 else "partial_success"
    message = (
        f"PDF scrape finished: ok={count_ok} duplicate={count_duplicate} failed={count_failed}"
    )
    LOGGER.info(message)
    print(message)
    return {
        "status": status,
        "message": message,
        "count_ok": count_ok,
        "count_duplicate": count_duplicate,
        "count_failed": count_failed,
    }


if __name__ == "__main__":
    result = main()
    if result["status"] == "failed":
        sys.exit(1)
