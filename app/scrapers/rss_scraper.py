"""RSS scraper for public feed sources.

This module fetches enabled RSS sources from the `sources` table and stores each
feed entry as a raw document with content-hash dedupe.

CLI:
    python -m app.scrapers.rss_scraper
"""

from __future__ import annotations

import hashlib
import json
import re
import socket
import sys
from contextlib import contextmanager

import feedparser

from app.db.connection import get_cursor
from app.utils.logging import get_logger

LOGGER = get_logger("rss_scraper")

USER_AGENT = "A2MarketSignal/0.1 (+contact: joho777@github)"
RSS_TIMEOUT_SECONDS = 30
RSS_CONTENT_TYPE = "application/rss+xml"


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def build_item_text(entry) -> str:
    content_value = ""
    content = entry.get("content")
    if content:
        content_value = content[0].get("value", "")
    return f"{entry.title}\n\n{entry.get('summary', '')}\n\n{content_value}"


def build_content_hash(url: str, item_text: str) -> str:
    normalized_text = normalize_text(item_text)
    payload = f"{url}\n{normalized_text}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@contextmanager
def socket_timeout(seconds: int):
    previous_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(seconds)
    try:
        yield
    finally:
        socket.setdefaulttimeout(previous_timeout)


def fetch_enabled_feeds() -> list[tuple[int, str, str]]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, url, name
            FROM sources
            WHERE source_type = 'rss' AND enabled = TRUE
            ORDER BY id
            """
        )
        return cur.fetchall()


def insert_entry(source_id: int, feed_url: str, entry) -> bool:
    item_text = build_item_text(entry)
    entry_url = entry.link
    content_hash = build_content_hash(entry_url, item_text)
    metadata = json.dumps(
        {
            "published": entry.get("published"),
            "feed_url": feed_url,
            "guid": entry.get("id") or entry.get("guid"),
        }
    )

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
                fetched_at,
                metadata
            )
            VALUES (%s, %s, %s, %s, NULL, %s, %s, %s, NOW(), %s::jsonb)
            ON CONFLICT (content_hash) DO NOTHING
            RETURNING id
            """,
            (
                source_id,
                entry_url,
                entry.title,
                item_text,
                content_hash,
                200,
                RSS_CONTENT_TYPE,
                metadata,
            ),
        )
        return cur.fetchone() is not None


def process_feed(source_id: int, feed_url: str, source_name: str) -> dict:
    result = {"status": "success", "items_stored": 0, "items_duplicate": 0}

    try:
        with socket_timeout(RSS_TIMEOUT_SECONDS):
            parsed_feed = feedparser.parse(
                feed_url,
                request_headers={"User-Agent": USER_AGENT},
                agent=USER_AGENT,
            )
    except Exception:
        LOGGER.exception("Failed to fetch RSS feed '%s' from %s", source_name, feed_url)
        return {"status": "failed", "items_stored": 0, "items_duplicate": 0}

    if getattr(parsed_feed, "bozo", False) and not getattr(parsed_feed, "entries", []):
        bozo_exception = getattr(parsed_feed, "bozo_exception", None)
        LOGGER.error(
            "RSS feed '%s' from %s could not be parsed: %s",
            source_name,
            feed_url,
            bozo_exception,
        )
        return {"status": "failed", "items_stored": 0, "items_duplicate": 0}

    for entry in parsed_feed.entries:
        try:
            if not getattr(entry, "title", None) or not getattr(entry, "link", None):
                raise ValueError("Feed entry missing required title or link")
            inserted = insert_entry(source_id, feed_url, entry)
            if inserted:
                result["items_stored"] += 1
            else:
                result["items_duplicate"] += 1
        except Exception:
            entry_link = entry.get("link", "<missing-link>")
            LOGGER.exception(
                "Failed to store RSS entry from feed '%s': %s",
                source_name,
                entry_link,
            )

    LOGGER.info(
        "Processed RSS feed '%s': stored=%d duplicate=%d",
        source_name,
        result["items_stored"],
        result["items_duplicate"],
    )
    return result


def main() -> dict:
    try:
        feeds = fetch_enabled_feeds()
    except Exception as exc:
        message = f"Failed to load RSS sources: {exc}"
        LOGGER.exception(message)
        result = {
            "status": "failed",
            "message": message,
            "feeds_ok": 0,
            "feeds_failed": 0,
            "items_stored": 0,
            "items_duplicate": 0,
        }
        print(message)
        return result

    feeds_ok = 0
    feeds_failed = 0
    items_stored = 0
    items_duplicate = 0

    for source_id, feed_url, source_name in feeds:
        feed_result = process_feed(source_id, feed_url, source_name)
        if feed_result["status"] == "success":
            feeds_ok += 1
        else:
            feeds_failed += 1
        items_stored += feed_result["items_stored"]
        items_duplicate += feed_result["items_duplicate"]

    status = "success" if feeds_failed == 0 else "partial_success"
    message = (
        f"RSS scrape complete: feeds_ok={feeds_ok} feeds_failed={feeds_failed} "
        f"items_stored={items_stored} items_duplicate={items_duplicate}"
    )
    result = {
        "status": status,
        "message": message,
        "feeds_ok": feeds_ok,
        "feeds_failed": feeds_failed,
        "items_stored": items_stored,
        "items_duplicate": items_duplicate,
    }
    LOGGER.info(message)
    print(message)
    return result


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        LOGGER.exception("rss_scraper failed")
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
