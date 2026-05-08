"""Database connection helpers for the A2 Market Signal pipeline.

This module centralizes Postgres access so every pipeline stage uses the same
environment-driven connection settings and commit / rollback behavior.
"""

from __future__ import annotations

import os
from contextlib import contextmanager

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # pragma: no cover - local fallback for bare environments.
    def load_dotenv():
        return False


load_dotenv()


def get_conn():
    """Return a new psycopg2 connection using DATABASE_URL from the environment."""
    try:
        import psycopg2
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "psycopg2 is not installed. Install requirements.txt in a supported project virtualenv."
        ) from exc

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is not set")
    return psycopg2.connect(database_url)


@contextmanager
def get_cursor():
    """Yield a cursor, committing on success and rolling back on exceptions."""
    conn = get_conn()
    cursor = conn.cursor()
    try:
        yield cursor
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()
