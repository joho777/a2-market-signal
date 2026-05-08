from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib import error, request

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # pragma: no cover - local fallback for bare environments.
    def load_dotenv():
        return False

from app.db.connection import get_conn
from app.utils.dates import today_local


load_dotenv()

REQUIRED_ENV_KEYS = [
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "DATABASE_URL",
    "LOCAL_BASE_URL",
    "LOCAL_MODEL_NAME",
    "LOCAL_API_KEY",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "FRED_API_KEY",
    "DELIVERY_EMAIL_TO",
    "DELIVERY_EMAIL_FROM",
    "SMTP_HOST",
    "SMTP_PORT",
    "FAIL_CLOSED_ON_LLM_ERROR",
    "FAIL_CLOSED_ON_NO_QUOTE",
    "FAIL_CLOSED_ON_VERIFIER_ERROR",
    "REQUIRE_HUMAN_REVIEW",
    "LOG_DIR",
    "BRIEFING_DIR",
    "TIMEZONE",
]

EXPECTED_TABLES = {
    "sources",
    "raw_documents",
    "document_relevance",
    "extracted_facts",
    "fact_verifications",
    "signals",
    "briefings",
    "pipeline_runs",
}


def check_env_keys() -> tuple[bool, str]:
    missing = [key for key in REQUIRED_ENV_KEYS if not os.getenv(key)]
    if missing:
        return False, f"Missing env keys: {', '.join(missing)}"
    return True, "All required env keys are present."


def check_db() -> tuple[bool, str]:
    try:
        conn = get_conn()
    except Exception as exc:
        return False, f"Database connection failed: {exc}"

    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                    """
                )
                table_names = {row[0] for row in cursor.fetchall()}
    except Exception as exc:
        return False, f"Database query failed: {exc}"
    finally:
        conn.close()

    missing_tables = sorted(EXPECTED_TABLES - table_names)
    if missing_tables:
        return False, f"Schema incomplete. Missing tables: {', '.join(missing_tables)}"
    return True, f"Database reachable and schema applied ({len(table_names)} tables found)."


def check_log_dir() -> tuple[bool, str]:
    log_dir = Path(os.getenv("LOG_DIR", "data/logs"))
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        probe = log_dir / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except Exception as exc:
        return False, f"Log directory not writable: {exc}"
    return True, f"Log directory is writable: {log_dir}"


def check_local_llm() -> tuple[bool, str]:
    base_url = os.getenv("LOCAL_BASE_URL", "").rstrip("/")
    if not base_url:
        return False, "LOCAL_BASE_URL is not set."

    url = f"{base_url}/models"
    try:
        with request.urlopen(url, timeout=5) as response:
            status_code = response.status
    except error.HTTPError as exc:
        return False, f"Local LLM endpoint returned HTTP {exc.code} at {url}"
    except Exception as exc:
        return False, f"Local LLM endpoint unreachable at {url}: {exc}"

    if 200 <= status_code < 300:
        return True, f"Local LLM endpoint reachable at {url}"
    return False, f"Local LLM endpoint returned HTTP {status_code} at {url}"


def check_openai_key() -> tuple[bool, str]:
    api_key = os.getenv("OPENAI_API_KEY", "")
    if not api_key or api_key == "PLACEHOLDER-DROP-REAL-KEY-HERE":
        return False, "OPENAI_API_KEY is missing or still set to the placeholder value."
    return True, "OpenAI API key is present."


def check_briefing_output() -> tuple[str, str]:
    today = today_local().isoformat()
    briefing_dir = Path(os.getenv("BRIEFING_DIR", "data/briefings"))
    briefing_path = briefing_dir / f"{today}-brief.md"
    if briefing_path.exists():
        return "PASS", f"Briefing markdown exists: {briefing_path}"
    return "WARN", f"Briefing markdown missing (allowed if blocked): {briefing_path}"


def check_verification_output() -> tuple[bool, str]:
    today = today_local().isoformat()
    verification_path = Path("data/verification") / f"{today}-verification.md"
    if verification_path.exists():
        return True, f"Verification report exists: {verification_path}"
    return False, f"Verification report missing: {verification_path}"


def check_raw_documents_today() -> tuple[bool, str]:
    today = today_local()
    try:
        conn = get_conn()
    except Exception as exc:
        return False, f"Database connection failed: {exc}"

    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM raw_documents
                    WHERE fetched_at::date = %s
                    """,
                    (today,),
                )
                row = cursor.fetchone()
    except Exception as exc:
        return False, f"raw_documents freshness query failed: {exc}"
    finally:
        conn.close()

    count = int(row[0]) if row else 0
    if count >= 1:
        return True, f"raw_documents rows found for {today.isoformat()}: {count}"
    return False, f"No raw_documents rows found for {today.isoformat()}"


def check_extracted_facts_today(local_llm_reachable: bool) -> tuple[str, str] | tuple[bool, str]:
    today = today_local()
    if not local_llm_reachable:
        return "WARN", "Skipped extracted_facts freshness check because the local LLM is unreachable."

    try:
        conn = get_conn()
    except Exception as exc:
        return False, f"Database connection failed: {exc}"

    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM extracted_facts
                    WHERE extracted_at::date = %s
                    """,
                    (today,),
                )
                row = cursor.fetchone()
    except Exception as exc:
        return False, f"extracted_facts freshness query failed: {exc}"
    finally:
        conn.close()

    count = int(row[0]) if row else 0
    if count >= 1:
        return True, f"extracted_facts rows found for {today.isoformat()}: {count}"
    return False, f"No extracted_facts rows found for {today.isoformat()}"


def normalize_check_result(result) -> tuple[str, str]:
    status, message = result
    if isinstance(status, bool):
        return ("PASS" if status else "FAIL", message)
    return status, message


def main() -> int:
    local_llm_ok, local_llm_message = check_local_llm()
    checks = [
        ("Env keys", check_env_keys),
        ("Database", check_db),
        ("Log dir", check_log_dir),
        ("Local LLM", lambda: (local_llm_ok, local_llm_message)),
        ("OpenAI key", check_openai_key),
        ("Briefing output", check_briefing_output),
        ("Verification output", check_verification_output),
        ("raw_documents today", check_raw_documents_today),
        ("extracted_facts today", lambda: check_extracted_facts_today(local_llm_ok)),
    ]

    print("Pipeline health check")
    print("=====================")

    all_passed = True
    for label, check in checks:
        status, message = normalize_check_result(check())
        print(f"[{status}] {label}: {message}")
        if status == "FAIL":
            all_passed = False

    if all_passed:
        print("Overall: PASS")
        return 0

    print("Overall: FAIL")
    return 1


if __name__ == "__main__":
    sys.exit(main())
