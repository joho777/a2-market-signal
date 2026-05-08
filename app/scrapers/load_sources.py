"""Source registry loader: reads config/sources.yaml and upserts into `sources` table.

Idempotent — re-running does not create duplicates. Updates name-conflicting rows
in place. Validates required fields and raises a clear error if any are missing.

CLI:
    python -m app.scrapers.load_sources
    python -m app.scrapers.load_sources --dry-run
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from app.db.connection import get_cursor
from app.utils.logging import get_logger

LOGGER = get_logger("load_sources")

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "sources.yaml"

REQUIRED_FIELDS = ("name", "source_type", "url")
OPTIONAL_FIELDS = ("region", "category", "cadence", "enabled", "requires_browser", "notes")
ALLOWED_FIELDS = set(REQUIRED_FIELDS) | set(OPTIONAL_FIELDS)


class SourceValidationError(ValueError):
    pass


def _validate(entry: dict, idx: int) -> None:
    if not isinstance(entry, dict):
        raise SourceValidationError(f"Source #{idx} is not a mapping: {entry!r}")
    for field in REQUIRED_FIELDS:
        if not entry.get(field):
            raise SourceValidationError(
                f"Source #{idx} ({entry.get('name', '<unnamed>')}) missing required field '{field}'."
            )
    unknown = set(entry.keys()) - ALLOWED_FIELDS
    if unknown:
        raise SourceValidationError(
            f"Source '{entry['name']}' has unknown fields: {sorted(unknown)}"
        )


def load_yaml(path: Path = CONFIG_PATH) -> list[dict]:
    if not path.exists():
        raise FileNotFoundError(f"sources.yaml not found at {path}")
    with path.open() as fh:
        data = yaml.safe_load(fh) or {}
    sources = data.get("sources") or []
    if not isinstance(sources, list):
        raise SourceValidationError("Top-level 'sources' must be a list.")
    for i, entry in enumerate(sources):
        _validate(entry, i)
    return sources


def upsert(entries: list[dict]) -> dict:
    inserted = 0
    updated = 0
    with get_cursor() as cur:
        for e in entries:
            cur.execute(
                """
                INSERT INTO sources (name, source_type, region, category, cadence, url, enabled, requires_browser, notes, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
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
                RETURNING (xmax = 0) AS inserted
                """,
                (
                    e["name"],
                    e["source_type"],
                    e.get("region"),
                    e.get("category"),
                    e.get("cadence"),
                    e["url"],
                    bool(e.get("enabled", True)),
                    bool(e.get("requires_browser", False)),
                    e.get("notes"),
                ),
            )
            row = cur.fetchone()
            if row and row[0]:
                inserted += 1
            else:
                updated += 1
    return {"inserted": inserted, "updated": updated, "total": len(entries)}


def main(dry_run: bool = False) -> dict:
    LOGGER.info("Loading sources from %s", CONFIG_PATH)
    entries = load_yaml()
    LOGGER.info("Validated %d source entries.", len(entries))
    if dry_run:
        msg = f"[dry-run] would upsert {len(entries)} sources"
        print(msg)
        return {"status": "skipped", "message": msg}
    result = upsert(entries)
    msg = f"Sources loaded: inserted={result['inserted']} updated={result['updated']} total={result['total']}"
    LOGGER.info(msg)
    print(msg)
    return {"status": "success", "message": msg}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Load sources from config/sources.yaml.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        main(dry_run=args.dry_run)
    except Exception as exc:
        LOGGER.exception("load_sources failed")
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
