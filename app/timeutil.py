"""时间工具。库内保存 UTC，界面按 Asia/Shanghai 显示。"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().replace(microsecond=0).isoformat()


def shanghai_now() -> datetime:
    return datetime.now(SHANGHAI)


def shanghai_today() -> str:
    return shanghai_now().date().isoformat()


def parse_iso(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def format_shanghai(value: str | None) -> str:
    if not value:
        return "—"
    return parse_iso(value).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")
