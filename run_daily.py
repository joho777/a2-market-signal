from __future__ import annotations

import argparse
import sys
import traceback
from dataclasses import dataclass
from typing import Callable

from app.db.connection import get_conn, get_cursor
from app.utils.dates import now_local, today_local
from app.utils.logging import get_logger


LOGGER = get_logger("run_daily")
PIPELINE_CONTEXT = {
    "use_fixtures": False,
    "verification_failed": False,
}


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


def _dry_run_stage(stage_name: str, message: str | None = None) -> dict:
    detail = message or f"Stage '{stage_name}' would run."
    return {"status": "skipped", "message": f"[dry-run] {detail}"}


def _normalize_stage_result(stage_name: str, result: dict | None) -> dict:
    normalized = dict(result or {"status": "success", "message": f"{stage_name} completed"})
    status = normalized.get("status", "success")
    if status == "partial_success":
        status = "success"
    elif status == "error":
        status = "failed"
    normalized["status"] = status
    return normalized


def _latest_briefing_id(run_date) -> int | None:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id
            FROM briefings
            WHERE briefing_date = %s
            ORDER BY id DESC
            LIMIT 1
            """,
            (run_date,),
        )
        row = cur.fetchone()
    return int(row[0]) if row else None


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
    if PIPELINE_CONTEXT["use_fixtures"]:
        if dry_run:
            return _dry_run_stage("scrape", "Fixture mode would load dry-run fixtures into the database.")
        from app.utils.fixtures import load_fixtures_into_db

        return _normalize_stage_result("scrape", load_fixtures_into_db())

    if dry_run:
        return _dry_run_stage("scrape", "All configured scrapers would run sequentially.")

    from app.scrapers.fred_scraper import main as fred_main
    from app.scrapers.freddie_pmms_scraper import main as pmms_main
    from app.scrapers.html_scraper import main as html_main
    from app.scrapers.pdf_scraper import main as pdf_main
    from app.scrapers.rss_scraper import main as rss_main

    scraper_handlers = [
        ("html_scraper", html_main),
        ("rss_scraper", rss_main),
        ("fred_scraper", fred_main),
        ("freddie_pmms_scraper", pmms_main),
        ("pdf_scraper", pdf_main),
    ]

    count_ok = 0
    count_fail = 0
    completed = 0

    failures = []
    for scraper_name, handler in scraper_handlers:
        try:
            result = _normalize_stage_result(scraper_name, handler())
        except Exception as exc:
            LOGGER.error("Scraper %s raised unexpectedly.\n%s", scraper_name, traceback.format_exc())
            failures.append((scraper_name, f"raised unexpectedly: {exc}"))
            count_fail += 1
            continue

        if result["status"] == "failed":
            LOGGER.warning("Scraper %s failed: %s — continuing with other scrapers.", scraper_name, result.get("message"))
            failures.append((scraper_name, result.get("message", "no message")))
            count_fail += int(result.get("count_fail", result.get("count_failed", 0)) or 0)
            continue

        count_ok += int(result.get("count_ok", result.get("items_stored", 0)) or 0)
        count_fail += int(
            result.get(
                "count_fail",
                result.get("count_failed", result.get("feeds_failed", 0)),
            )
            or 0
        )
        completed += 1

    # Fail closed only if EVERY scraper failed. Otherwise partial success.
    if completed == 0:
        return {
            "status": "failed",
            "message": f"All {len(scraper_handlers)} scrapers failed: {failures}",
            "count_ok": count_ok,
            "count_fail": count_fail,
        }

    status = "success" if not failures else "partial_success"
    return {
        "status": status if status != "partial_success" else "success",  # treat partial as success — pipeline continues
        "message": f"Completed {completed}/{len(scraper_handlers)} scraper(s): count_ok={count_ok} count_fail={count_fail}; failures={[f[0] for f in failures]}",
        "count_ok": count_ok,
        "count_fail": count_fail,
    }


def stage_classify_relevance(dry_run: bool) -> dict:
    if dry_run:
        return _dry_run_stage("classify_relevance")
    from app.extractors.relevance_classifier import main as relevance_main

    return _normalize_stage_result("classify_relevance", relevance_main())


def stage_extract_facts(dry_run: bool) -> dict:
    if dry_run:
        return _dry_run_stage("extract_facts")
    from app.extractors.extract_facts import main as extract_facts_main

    return _normalize_stage_result("extract_facts", extract_facts_main())


def stage_validate_facts(dry_run: bool) -> dict:
    if dry_run:
        return _dry_run_stage("validate_facts")
    from app.extractors.validate_facts import main as validate_facts_main

    return _normalize_stage_result("validate_facts", validate_facts_main())


def stage_verify_facts(dry_run: bool) -> dict:
    if dry_run:
        return _dry_run_stage("verify_facts")
    from app.extractors.gpt_verify import main as gpt_verify_main

    result = _normalize_stage_result("verify_facts", gpt_verify_main())
    PIPELINE_CONTEXT["verification_failed"] = result["status"] == "failed"
    if PIPELINE_CONTEXT["verification_failed"]:
        message = result.get("message", "GPT verification failed.")
        result["message"] = f"{message} Downstream publication stages will be skipped."
    return result


def stage_generate_signals(dry_run: bool) -> dict:
    if dry_run:
        return _dry_run_stage("generate_signals")
    from app.extractors.generate_signals import main as generate_signals_main

    return _normalize_stage_result("generate_signals", generate_signals_main())


def stage_generate_briefing(dry_run: bool) -> dict:
    if PIPELINE_CONTEXT["verification_failed"]:
        return {
            "status": "skipped",
            "message": "Skipped because verify_facts failed and publication is fail-closed.",
        }
    if dry_run:
        return _dry_run_stage("generate_briefing")

    from app.briefing.gpt_finalize import main as finalize_main
    from app.briefing.render import render_and_store_briefing, render_verification_report
    from app.utils.gates import evaluate_publication_gates

    finalize_result = _normalize_stage_result("generate_briefing", finalize_main())
    if finalize_result["status"] != "success":
        return finalize_result

    run_date = today_local()
    briefing_id = _latest_briefing_id(run_date)
    if briefing_id is None:
        return {
            "status": "failed",
            "message": f"No briefing row found for {run_date.isoformat()} after finalization.",
        }

    gate_result = evaluate_publication_gates(briefing_id)
    render_result = render_and_store_briefing(briefing_id)
    render_verification_report(run_date)

    return {
        "status": "success",
        "message": (
            f"{finalize_result.get('message', 'Stored briefing.')} "
            f"Gate status={gate_result.status}. "
            f"{render_result.get('message', 'Rendered briefing.')} "
            f"Rendered verification report for {run_date.isoformat()}."
        ),
        "briefing_id": briefing_id,
        "gate_status": gate_result.status,
        "publishable": gate_result.publishable,
        "gate_reasons": gate_result.reasons,
    }


def stage_deliver(dry_run: bool) -> dict:
    if PIPELINE_CONTEXT["verification_failed"]:
        return {
            "status": "skipped",
            "message": "Skipped because verify_facts failed and downstream delivery is blocked.",
        }
    if dry_run:
        return _dry_run_stage("deliver")

    from app.delivery.email_stub import deliver_briefing

    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id
            FROM briefings
            WHERE briefing_date = %s
            ORDER BY id DESC
            LIMIT 1
            """,
            (today_local(),),
        )
        row = cur.fetchone()

    if not row:
        return {"status": "skipped", "message": "no briefing for today"}

    return _normalize_stage_result("deliver", deliver_briefing(int(row[0])))


STAGES = [
    StageDefinition("load_sources", stage_load_sources),
    StageDefinition("scrape", stage_scrape),
    StageDefinition("classify_relevance", stage_classify_relevance),
    StageDefinition("extract_facts", stage_extract_facts),
    StageDefinition("validate_facts", stage_validate_facts),
    StageDefinition("generate_signals", stage_generate_signals),
    StageDefinition("verify_facts", stage_verify_facts),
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
        safe_update_pipeline_run(run_id, status, message if status == "failed" else None)
        if message:
            LOGGER.info("%s", message)
            print(f"{stage.name}: {status} - {message}")
        else:
            print(f"{stage.name}: {status}")
        if status == "failed":
            if stage.name == "verify_facts":
                LOGGER.warning("Stage %s failed; continuing so downstream stages can skip cleanly.", stage.name)
                return status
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
    parser.add_argument(
        "--use-fixtures",
        action="store_true",
        help="Skip scraping and load data/fixtures/raw_documents.json before continuing the pipeline.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from app.utils.fixtures import is_fixture_mode

    PIPELINE_CONTEXT["use_fixtures"] = bool(args.use_fixtures or is_fixture_mode())
    PIPELINE_CONTEXT["verification_failed"] = False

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
