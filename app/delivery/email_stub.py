"""Draft delivery stub for briefings.

This module NEVER auto-publishes to paid subscribers. Real publication
channels are deliberately not integrated.
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import sys
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

from app.db.connection import get_cursor
from app.utils.logging import get_logger


LOGGER = get_logger("email_stub")
READY_FOR_REVIEW = "ready_for_review"
BRIEFING_OUTPUT_DIR = Path(os.getenv("BRIEFING_DIR", "data/briefings"))
VERIFICATION_OUTPUT_DIR = Path("data/verification")


def _coerce_mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _load_briefing(briefing_id: int) -> dict[str, Any]:
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, briefing_date, markdown, metadata
            FROM briefings
            WHERE id = %s
            """,
            (briefing_id,),
        )
        row = cur.fetchone()

    if not row:
        raise ValueError(f"Briefing {briefing_id} not found")

    metadata = _coerce_mapping(row[3])
    return {
        "id": int(row[0]),
        "briefing_date": row[1],
        "markdown": row[2] or "",
        "metadata": metadata,
        "gate_status": str(metadata.get("gate_status") or "").strip(),
    }


def _extract_title(metadata: dict[str, Any], briefing_date) -> str:
    for key in ("briefing", "final_briefing", "gpt_final_briefing", "briefing_json", "final_json"):
        candidate = _coerce_mapping(metadata.get(key))
        title = str(candidate.get("title") or "").strip()
        if title:
            return title

    title = str(metadata.get("title") or "").strip()
    if title:
        return title

    return f"Ann Arbor Market Briefing — {briefing_date.isoformat()}"


def _artifact_paths(briefing_date) -> tuple[Path, Path]:
    brief_path = BRIEFING_OUTPUT_DIR / f"{briefing_date.isoformat()}-brief.md"
    verification_path = VERIFICATION_OUTPUT_DIR / f"{briefing_date.isoformat()}-verification.md"
    return brief_path, verification_path


def _print_artifact_paths(brief_path: Path, verification_path: Path) -> None:
    print(f"Briefing markdown: {brief_path}")
    print(f"Verification markdown: {verification_path}")


def _smtp_config() -> dict[str, str] | None:
    from_email = os.getenv("BRIEFING_FROM_EMAIL", "").strip()
    to_email = os.getenv("BRIEFING_TO_EMAIL", "").strip()
    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_port = os.getenv("SMTP_PORT", "").strip()
    if not all((from_email, to_email, smtp_host, smtp_port)):
        return None
    return {
        "from_email": from_email,
        "to_email": to_email,
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_user": os.getenv("SMTP_USER", "").strip(),
        "smtp_password": os.getenv("SMTP_PASSWORD", "").strip(),
    }


def _read_attachment(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _build_message(
    *,
    from_email: str,
    to_email: str,
    subject: str,
    briefing_markdown: str,
    verification_markdown: str,
    verification_filename: str,
) -> MIMEMultipart:
    message = MIMEMultipart()
    message["Subject"] = subject
    message["From"] = from_email
    message["To"] = to_email

    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText(briefing_markdown, "plain", "utf-8"))
    message.attach(alternative)

    attachment = MIMEApplication(verification_markdown.encode("utf-8"), _subtype="markdown")
    attachment.add_header("Content-Disposition", "attachment", filename=verification_filename)
    message.attach(attachment)
    return message


def _mark_delivered(briefing_id: int) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE briefings
            SET delivered = TRUE,
                delivered_at = NOW()
            WHERE id = %s
            """,
            (briefing_id,),
        )


def deliver_briefing(briefing_id: int) -> dict[str, Any]:
    briefing = _load_briefing(briefing_id)
    brief_path, verification_path = _artifact_paths(briefing["briefing_date"])
    _print_artifact_paths(brief_path, verification_path)

    if briefing["gate_status"] != READY_FOR_REVIEW:
        LOGGER.info(
            "Skipping briefing %s delivery because gate_status=%r",
            briefing_id,
            briefing["gate_status"],
        )
        return {
            "status": "skipped",
            "reason": "blocked",
            "message": f"Delivery blocked because gate_status={briefing['gate_status'] or 'missing'}",
        }

    smtp_config = _smtp_config()
    if smtp_config is None:
        LOGGER.info("SMTP configuration missing; leaving briefing %s undelivered.", briefing_id)
        return {
            "status": "skipped",
            "message": "SMTP not configured; printed local artifact paths only.",
            "briefing_id": briefing_id,
        }

    try:
        verification_markdown = _read_attachment(verification_path)
        message = _build_message(
            from_email=smtp_config["from_email"],
            to_email=smtp_config["to_email"],
            subject=(
                f"[A2 DRAFT — REVIEW] {briefing['briefing_date'].isoformat()}: "
                f"{_extract_title(briefing['metadata'], briefing['briefing_date'])}"
            ),
            briefing_markdown=briefing["markdown"],
            verification_markdown=verification_markdown,
            verification_filename=verification_path.name,
        )

        with smtplib.SMTP(smtp_config["smtp_host"], int(smtp_config["smtp_port"])) as smtp:
            if smtp_config["smtp_user"] and smtp_config["smtp_password"]:
                smtp.login(smtp_config["smtp_user"], smtp_config["smtp_password"])
            smtp.sendmail(
                smtp_config["from_email"],
                [smtp_config["to_email"]],
                message.as_string(),
            )
    except Exception as exc:
        LOGGER.error("Failed to deliver briefing %s: %s", briefing_id, exc, exc_info=True)
        return {
            "status": "failed",
            "message": f"Failed to deliver briefing {briefing_id}: {exc}",
            "briefing_id": briefing_id,
        }

    _mark_delivered(briefing_id)
    LOGGER.info("Delivered briefing %s via SMTP.", briefing_id)
    return {
        "status": "success",
        "message": f"Delivered briefing {briefing_id}",
        "briefing_id": briefing_id,
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deliver a draft briefing via the local email stub.")
    parser.add_argument("briefing_id", type=int, help="Briefing row id to deliver.")
    return parser


if __name__ == "__main__":
    args = _build_cli_parser().parse_args()
    result = deliver_briefing(args.briefing_id)
    print(json.dumps(result, default=str))
    sys.exit(0 if result["status"] != "failed" else 1)
