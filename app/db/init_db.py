from __future__ import annotations

from pathlib import Path

from app.db.connection import get_conn


def main() -> int:
    schema_path = Path(__file__).with_name("schema.sql")
    schema_sql = schema_path.read_text(encoding="utf-8")

    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(schema_sql)
                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                    """
                )
                table_count = cursor.fetchone()[0]
    finally:
        conn.close()

    print(f"schema applied ({table_count} tables)")
    return table_count


if __name__ == "__main__":
    main()
