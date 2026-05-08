from __future__ import annotations

import argparse
import sys

from run_daily import STAGES, execute_stage


SCRAPER_STAGE_NAMES = {"load_sources", "scrape"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run scraper-only pipeline stages.")
    parser.add_argument("--dry-run", action="store_true", help="Print what would run without writing to the database.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    stages_to_run = [stage for stage in STAGES if stage.name in SCRAPER_STAGE_NAMES]

    print("Planned scraper stages:")
    for stage in stages_to_run:
        print(f" - {stage.name}")

    for stage in stages_to_run:
        try:
            execute_stage(stage, dry_run=args.dry_run)
        except Exception as exc:
            print(str(exc))
            return 1

    print("Scraper stages finished cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
