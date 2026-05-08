from __future__ import annotations

import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # pragma: no cover - local fallback for bare environments.
    def load_dotenv():
        return False


load_dotenv()


def _get_timezone() -> ZoneInfo:
    timezone_name = os.getenv("TIMEZONE", "America/Detroit")
    return ZoneInfo(timezone_name)


def now_local() -> datetime:
    return datetime.now(_get_timezone())


def today_local() -> date:
    return now_local().date()
