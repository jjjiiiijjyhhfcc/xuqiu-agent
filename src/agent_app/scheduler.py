"""
定时任务调度器 — 支持搜索获客和情报扫描的定时自动执行。
以后台守护线程运行，每 30 秒检查一次到期任务。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from agent_app.config import settings
from agent_app.storage import Storage

logger = logging.getLogger(__name__)

TASK_TYPES = {
    "search_leads": "搜索获客",
    "signal_scan": "情报扫描",
}

INTERVAL_PRESETS = [
    (30, "每30分钟"),
    (60, "每1小时"),
    (180, "每3小时"),
    (360, "每6小时"),
    (720, "每12小时"),
    (1440, "每天"),
    (4320, "每3天"),
    (10080, "每周"),
    (43200, "每月(30天)"),
]


def compute_next_run(interval_minutes: int, from_time: Optional[datetime] = None) -> str:
    base = from_time or datetime.now(timezone.utc)
    return (base + timedelta(minutes=interval_minutes)).isoformat()


def _get_storage() -> Storage:
    settings.ensure_paths()
    storage = Storage(settings.agent_db_path)
    storage.init_db()
    return storage


def _execute_search_leads(params: dict, storage: Storage) -> str:
    from agent_app.lead_extraction import crawl_urls_and_extract, extract_leads_from_text, search_ddg

    keyword = params.get("keyword", "").strip()
    max_results = int(params.get("max_results", 10))
    auto_import = params.get("auto_import", True)

    if not keyword:
        raise ValueError("搜索关键词不能为空")

    results = asyncio.run(search_ddg(keyword, max_results=max_results))
    if not results:
        return "搜索无结果"

    url_list = [r["href"] for r in results if r.get("href")]
    combined_text = asyncio.run(crawl_urls_and_extract(url_list))
    if not combined_text.strip():
        return f"搜索到 {len(url_list)} 个链接但未提取到内容"

    leads = extract_leads_from_text(settings, combined_text,
                                     source_label=f"定时搜索: {keyword}")

    if auto_import and leads:
        for lead in leads:
            lead.source = "scheduled_search"
        inserted, skipped = storage.insert_leads_dedup(leads)
        return f"搜索「{keyword}」→ {len(url_list)} 个网页 → 提取 {len(leads)} 条线索 → 入库 {inserted} 条（重复 {skipped}）"

    return f"搜索「{keyword}」→ 提取 {len(leads)} 条线索（未自动入库）"


def _execute_signal_scan(params: dict, storage: Storage) -> str:
    from agent_app.schemas import SignalTarget
    from agent_app.signals import check_all_signals

    target_ids = params.get("target_ids", [])

    rows = storage.list_signal_targets()
    all_targets = [
        SignalTarget(
            id=int(t["id"]), name=t["name"], type=t["type"],
            keywords=json.loads(t["keywords"]) if t["keywords"] else [],
            is_active=bool(t["is_active"]),
        )
        for t in rows
    ]

    if target_ids:
        targets = [t for t in all_targets if t.id in target_ids]
    else:
        targets = [t for t in all_targets if t.is_active]

    if not targets:
        return "没有可扫描的监控目标"

    alerts = asyncio.run(check_all_signals(targets))
    if alerts:
        storage.insert_signal_alerts(alerts)

    now = datetime.now(timezone.utc).isoformat()
    for t in targets:
        storage.update_signal_target_checked(t.id, now)

    hot = sum(1 for a in alerts if a.priority == "hot")
    target_names = ", ".join(t.name for t in targets[:3])
    suffix = f"等{len(targets)}个" if len(targets) > 3 else ""
    return f"扫描 {target_names}{suffix} → 发现 {len(alerts)} 条信号（{hot} 条热点）"


_EXECUTORS = {
    "search_leads": _execute_search_leads,
    "signal_scan": _execute_signal_scan,
}


def execute_task(task_row) -> str:
    task_type = task_row["task_type"]
    params = json.loads(task_row["params_json"]) if task_row["params_json"] else {}

    executor = _EXECUTORS.get(task_type)
    if not executor:
        raise ValueError(f"未知任务类型: {task_type}")

    storage = _get_storage()
    return executor(params, storage)


def run_due_tasks() -> int:
    storage = _get_storage()
    due = storage.list_due_tasks()
    if not due:
        return 0

    executed = 0
    for task in due:
        task_id = int(task["id"])
        interval = int(task["interval_minutes"])
        task_name = task["name"]

        storage.mark_task_started(task_id)
        next_run = compute_next_run(interval)

        try:
            result_msg = execute_task(task)
            storage.mark_task_completed(task_id, next_run)
            logger.info("定时任务 #%d「%s」执行成功: %s", task_id, task_name, result_msg)
            executed += 1
        except Exception as exc:
            storage.mark_task_failed(task_id, str(exc), next_run)
            logger.error("定时任务 #%d「%s」执行失败: %s", task_id, task_name, exc)

    return executed


class SchedulerThread(threading.Thread):
    def __init__(self, check_interval: int = 30):
        super().__init__(daemon=True, name="scheduler")
        self.check_interval = check_interval
        self._stop_event = threading.Event()

    def run(self) -> None:
        logger.info("定时调度器已启动 (检查间隔 %ds)", self.check_interval)
        while not self._stop_event.is_set():
            try:
                count = run_due_tasks()
                if count:
                    logger.info("本轮执行了 %d 个定时任务", count)
            except Exception as exc:
                logger.error("调度器轮询异常: %s", exc)
            self._stop_event.wait(self.check_interval)

    def stop(self) -> None:
        self._stop_event.set()


_scheduler_instance: Optional[SchedulerThread] = None


def start_scheduler() -> SchedulerThread:
    global _scheduler_instance
    if _scheduler_instance is not None and _scheduler_instance.is_alive():
        return _scheduler_instance
    _scheduler_instance = SchedulerThread(check_interval=30)
    _scheduler_instance.start()
    return _scheduler_instance


def stop_scheduler() -> None:
    global _scheduler_instance
    if _scheduler_instance is not None:
        _scheduler_instance.stop()
        _scheduler_instance = None
