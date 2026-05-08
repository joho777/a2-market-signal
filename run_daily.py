from __future__ import annotations

import argparse
import sys
import traceback
from dataclasses import dataclass
from typing import Callable

from app.db.connection import get_conn
from app.utils.dates import now_local, today_local
from app.utils.logging import get_logger


LOGGER = get_logger("run_daily")


class StageFailure(Exception):
    """Raised when a pipeline stage fails and the pipeline must stop."""


@dataclass(frozen=True)
class StageDefinition:
    name: str
    handler: Callable[[bool], dict]


def _todo_stage(stage_name: str, dry_run: bool) -> dict:
    message = f"TODO: stage '{stage_name}' is not implemented yet."
    if dry_run:
        return {"status": "skipped", "message": f"[dry-run] {message}"}
    return {"status": "skipped", "message": message}


def stage_load_sources(dry_run: bool) -> dict:
    try:
        from app.scrapers.load_sources import main as load_sources_main
    except ImportError:
        return {
            "status": "skipped",
            "message": "TODO: app.scrapers.load_sources.main is not importable yet.",
        }

    return load_sources_main(dry_run=dry_run) or {"status": "success", "message": "load_sources completed"}


def stage_scrape(dry_run: bool) -> dict:
    return _todo_stage("scrape", dry_run)


def stage_classify_relevance(dry_run: bool) -> dict:
    return _todo_stage("classify_relevance", dry_run)


def stage_extract_facts(dry_run: bool) -> dict:
    return _todo_stage("extract_facts", dry_run)


def stage_verify_facts(dry_run: bool) -> dict:
    return _todo_stage("verify_facts", dry_run)


def stage_generate_signals(dry_run: bool) -> dict:
    return _todo_stage("generate_signals", dry_run)


def stage_generate_briefing(dry_run: bool) -> dict:
    return _todo_stage("generate_briefing", dry_run)


def stage_deliver(dry_run: bool) -> dict:
    return _todo_stage("deliver", dry_run)


STAGES = [
    StageDefinition("load_sources", stage_load_sources),
    StageDefinition("scrape", stage_scrape),
    StageDefinition("classify_relevance", stage_classify_relevance),
    StageDefinition("extract_facts", stage_extract_facts),
    StageDefinition("verify_facts", stage_verify_facts),
    StageDefinition("generate_signals", stage_generate_signals),
    StageDefinition("generate_briefing", stage_generate_briefing),
    StageDefinition("deliver", stage_deliver),
]


def insert_pipeline_run(stage_name: str, run_date):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO pipeline_runs (run_date, stage, status)
                    VALUES (%s, %s, 'started')
                    RETURNING id
                    """,
                    (run_date, stage_name),
                )
                return cursor.fetchone()[0]
    finally:
        conn.close()


def update_pipeline_run(run_id: int, status: str, error_message: str | None = None):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE pipeline_runs
                    SET status = %s,
                        finished_at = %s,
                        error_message = %s
                    WHERE id = %s
                    """,
                    (status, now_local(), error_message, run_id),
                )
    finally:
        conn.close()


def safe_update_pipeline_run(run_id: int, status: str, error_message: str | None = None):
    try:
        update_pipeline_run(run_id, status, error_message)
    except Exception:
        LOGGER.error(
            "Failed to update pipeline_runs row %s to status '%s'.\n%s",
            run_id,
            status,
            traceback.format_exc(),
        )


def execute_stage(stage: StageDefinition, dry_run: bool) -> str:
    LOGGER.info("Starting stage: %s", stage.name)

    if dry_run:
        result = stage.handler(True)
        status = result.get("status", "success")
        message = result.get("message", f"[dry-run] {stage.name} would run.")
        print(f"{stage.name}: {status} - {message}")
        LOGGER.info("Dry run stage %s => %s", stage.name, status)
        return status

    try:
        run_id = insert_pipeline_run(stage.name, today_local())
    except Exception as exc:
        traceback_text = traceback.format_exc()
        LOGGER.error("Failed to record stage start for %s.\n%s", stage.name, traceback_text)
        raise StageFailure(
            f"Stage '{stage.name}' failed before execution. Next action: confirm DATABASE_URL, "
            "start Postgres, apply the schema, and rerun the pipeline."
        ) from exc

    try:
        result = stage.handler(False)
        status = result.get("status", "success")
        message = result.get("message")
        if status not in {"success", "failed", "skipped"}:
            raise ValueError(f"Invalid stage status '{status}' for stage '{stage.name}'")
        safe_update_pipeline_run(run_id, status)
        if message:
            LOGGER.info("%s", message)
            print(f"{stage.name}: {status} - {message}")
        else:
            print(f"{stage.name}: {status}")
        if status == "failed":
            raise StageFailure(f"Stage '{stage.name}' reported failure.")
        return status
    except Exception as exc:
        traceback_text = traceback.format_exc()
        LOGGER.error("Stage %s failed.\n%s", stage.name, traceback_text)
        safe_update_pipeline_run(run_id, "failed", str(exc))
        raise StageFailure(
            f"Stage '{stage.name}' failed. Next action: inspect data/logs/run_daily-"
            f"{today_local().isoformat()}.log and resolve the underlying error before rerunning."
        ) from exc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the A2 Market Signal pipeline.")
    parser.add_argument("--stage", choices=[stage.name for stage in STAGES], help="Run a single stage by name.")
    parser.add_argument("--dry-run", action="store_true", help="Print what would run without writing to the database.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    stages_to_run = [stage for stage in STAGES if stage.name == args.stage] if args.stage else STAGES

    print("Planned stages:")
    for stage in stages_to_run:
        print(f" - {stage.name}")

    for stage in stages_to_run:
        try:
            execute_stage(stage, dry_run=args.dry_run)
        except StageFailure as exc:
            print(str(exc))
            LOGGER.error("%s", exc)
            return 1

    print("Pipeline finished cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
