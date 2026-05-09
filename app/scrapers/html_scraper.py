"""Generic HTML scraper for enabled `html` sources.

This scraper fetches registered source URLs, extracts readable text, and stores
raw documents in Postgres with content-hash deduplication.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

import requests
import trafilatura
from bs4 import BeautifulSoup

from app.db.connection import get_cursor
from app.utils.logging import get_logger

LOGGER = get_logger("html_scraper")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
)
EXTRA_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
HTML_TIMEOUT_SECONDS = 30
MAX_REDIRECTS = 5


@dataclass(frozen=True)
class Source:
    id: int
    url: str
    name: str
    requires_browser: bool


def _normalize_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _extract_title(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")

    if soup.title:
        title_text = soup.title.get_text(strip=True)
        if title_text:
            return title_text

    h1 = soup.find("h1")
    if h1:
        h1_text = h1.get_text(strip=True)
        if h1_text:
            return h1_text

    return None


def _extract_text(html: str) -> str:
    extracted = trafilatura.extract(
        html,
        include_comments=False,
        include_tables=False,
    )
    if extracted is not None:
        return extracted

    soup = BeautifulSoup(html, "html.parser")
    return soup.get_text(separator=" ", strip=True)


def _content_hash(url: str, raw_text: str) -> str:
    normalized_text = _normalize_text(raw_text)
    payload = f"{url}\n{normalized_text}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _get_sources() -> list[Source]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, url, name, requires_browser
            FROM sources
            WHERE source_type = %s AND enabled = TRUE
            ORDER BY id
            """,
            ("html",),
        )
        rows = cur.fetchall()

    return [Source(id=row[0], url=row[1], name=row[2], requires_browser=row[3]) for row in rows]


def _store_document(
    source: Source,
    *,
    title: str | None,
    raw_text: str,
    raw_html: str,
    status_code: int,
    content_type: str | None,
    metadata: dict,
) -> bool:
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO raw_documents (
                source_id,
                url,
                title,
                raw_text,
                raw_html,
                content_hash,
                status_code,
                content_type,
                metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (content_hash) DO NOTHING
            RETURNING id
            """,
            (
                source.id,
                source.url,
                title,
                raw_text,
                raw_html,
                _content_hash(source.url, raw_text),
                status_code,
                content_type,
                json.dumps(metadata),
            ),
        )
        return cur.fetchone() is not None


def main() -> dict:
    count_ok = 0
    count_duplicate = 0
    count_fail = 0
    count_skip = 0

    try:
        sources = _get_sources()
    except Exception as exc:
        LOGGER.exception("failed to load html sources")
        return {
            "status": "error",
            "message": f"HTML scrape failed before fetch: {exc}",
            "count_ok": 0,
            "count_duplicate": 0,
            "count_fail": 1,
        }

    with requests.Session() as session:
        session.headers.update({"User-Agent": USER_AGENT, **EXTRA_HEADERS})
        session.max_redirects = MAX_REDIRECTS

        for source in sources:
            if source.requires_browser:
                count_skip += 1
                LOGGER.info("%s | skipped: needs browser (not implemented)", source.name)
                continue

            try:
                response = session.get(
                    source.url,
                    allow_redirects=True,
                    timeout=HTML_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                count_fail += 1
                LOGGER.error("%s | failed: %s", source.name, exc)
                continue

            content_bytes = len(response.content)
            status_code = response.status_code
            content_type = response.headers.get("Content-Type")

            if response.status_code >= 400:
                count_fail += 1
                LOGGER.error(
                    "%s | status=%s bytes=%s failed: HTTP %s",
                    source.name,
                    status_code,
                    content_bytes,
                    status_code,
                )
                continue

            raw_html = response.text
            title = _extract_title(raw_html)
            raw_text = _extract_text(raw_html)

            if not raw_text:
                LOGGER.warning(
                    "%s | status=%s bytes=%s warning: empty extracted text",
                    source.name,
                    status_code,
                    content_bytes,
                )

            metadata = {
                "requested_url": source.url,
                "final_url": response.url,
                "redirected": response.url != source.url,
            }

            try:
                stored = _store_document(
                    source,
                    title=title,
                    raw_text=raw_text,
                    raw_html=raw_html,
                    status_code=status_code,
                    content_type=content_type,
                    metadata=metadata,
                )
            except Exception as exc:
                count_fail += 1
                LOGGER.error(
                    "%s | status=%s bytes=%s failed: %s",
                    source.name,
                    status_code,
                    content_bytes,
                    exc,
                )
                continue

            if stored:
                count_ok += 1
                LOGGER.info(
                    "%s | status=%s bytes=%s stored",
                    source.name,
                    status_code,
                    content_bytes,
                )
            else:
                count_duplicate += 1
                LOGGER.info(
                    "%s | status=%s bytes=%s duplicate (skipped)",
                    source.name,
                    status_code,
                    content_bytes,
                )

    message = (
        f"HTML scrape complete: ok={count_ok} duplicate={count_duplicate} "
        f"failed={count_fail} skipped={count_skip}"
    )
    status = "success" if count_fail == 0 else "partial_success"
    return {
        "status": status,
        "message": message,
        "count_ok": count_ok,
        "count_duplicate": count_duplicate,
        "count_fail": count_fail,
    }


if __name__ == "__main__":
    result = main()
    print(result)
