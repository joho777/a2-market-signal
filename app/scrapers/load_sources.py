from __future__ import annotations

from app.utils.logging import get_logger


LOGGER = get_logger("load_sources")


def main(*, dry_run: bool = False):
    """Placeholder source-loader entrypoint for the future scraper ticket."""
    # TODO(TDHC-36): Load source definitions from YAML and sync them into Postgres.
    message = "TODO: load_sources is not implemented yet; source loading is skipped."
    LOGGER.warning(message)
    if dry_run:
        return {"status": "skipped", "message": f"[dry-run] {message}"}
    return {"status": "skipped", "message": message}


if __name__ == "__main__":
    main()
