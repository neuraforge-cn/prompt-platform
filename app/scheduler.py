"""每日采集调度。时区固定为 Asia/Shanghai，默认每天 03:00。"""

from __future__ import annotations

import logging
import os
import threading

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app import db
from app.collection import run_collection
from app.timeutil import SHANGHAI, shanghai_today

logger = logging.getLogger("prompt.scheduler")

_scheduler: BackgroundScheduler | None = None
_catchup_lock = threading.Lock()


def scheduler_disabled() -> bool:
    return (os.environ.get("PROMPT_DISABLE_SCHEDULER") or "").strip() in ("1", "true", "yes")


def _already_ran_today() -> bool:
    row = db.query_one(
        """
        SELECT id FROM collection_runs
        WHERE trigger IN ('scheduled', 'catchup')
          AND status IN ('success', 'partial')
          AND started_at >= ?
        ORDER BY id DESC LIMIT 1
        """,
        (shanghai_today() + "T00:00:00",),
    )
    # started_at 存的是 UTC，不能直接和上海日期字符串比较。改为在 Python 里判断。
    return False if row is None else _run_is_today(row["id"])


def _run_is_today(run_id: int) -> bool:
    from app.timeutil import parse_iso

    row = db.query_one(
        "SELECT started_at, status, trigger, added, updated, skipped, failed_sources FROM collection_runs WHERE id = ?",
        (run_id,),
    )
    if not row:
        return False
    started = parse_iso(row["started_at"]).astimezone(SHANGHAI).date().isoformat()
    return started == shanghai_today() and _daily_run_counts(row)


def ran_successfully_today() -> bool:
    rows = db.query(
        """
        SELECT started_at, status, trigger, added, updated, skipped, failed_sources FROM collection_runs
        WHERE trigger IN ('scheduled', 'catchup')
        ORDER BY id DESC LIMIT 20
        """
    )
    from app.timeutil import parse_iso

    today = shanghai_today()
    for row in rows:
        if not _daily_run_counts(row):
            continue
        started = parse_iso(row["started_at"]).astimezone(SHANGHAI).date().isoformat()
        if started == today:
            return True
    return False


def _daily_run_counts(row: dict) -> bool:
    """全部来源都失败、且没有新增、更新或跳过的记录，不算当天已经采集过。"""
    if row["status"] == "success":
        return True
    if row["status"] != "partial":
        return False
    added = int(row.get("added") or 0)
    updated = int(row.get("updated") or 0)
    skipped = int(row.get("skipped") or 0)
    failed = int(row.get("failed_sources") or 0)
    if failed and added == 0 and updated == 0 and skipped == 0:
        return False
    return True


def scheduled_job() -> None:
    logger.info("开始执行每日采集")
    try:
        result = run_collection("scheduled")
        logger.info("每日采集结束：%s", result.get("status"))
    except Exception:
        logger.exception("每日采集失败")


def catch_up_if_needed() -> None:
    if scheduler_disabled():
        return
    if ran_successfully_today():
        return
    if not _catchup_lock.acquire(blocking=False):
        return

    def _run() -> None:
        try:
            if not ran_successfully_today():
                run_collection("catchup")
        except Exception:
            logger.exception("补跑每日采集失败")
        finally:
            _catchup_lock.release()

    threading.Thread(target=_run, name="collection-catchup", daemon=True).start()


def start_scheduler() -> None:
    global _scheduler
    if scheduler_disabled() or _scheduler is not None:
        return
    scheduler = BackgroundScheduler(timezone=SHANGHAI)
    scheduler.add_job(
        scheduled_job,
        CronTrigger(hour=3, minute=0, timezone=SHANGHAI),
        id="daily-collection",
        replace_existing=True,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info("已启动每日采集调度：Asia/Shanghai 03:00")


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
