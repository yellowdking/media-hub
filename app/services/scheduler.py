"""Asyncio periodic background scheduler with per-job locking and status tracking."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable

from app.clients.rss import redact_rss_secrets
from app.db.connection import utc_now_iso

logger = logging.getLogger(__name__)


@dataclass
class ScheduledJob:
    """Definition and runtime status of a periodic background task."""

    name: str
    interval_seconds: int
    fn: Callable[[], Any]
    manual_triggerable: bool = True
    interval_fn: Callable[[], int] | None = None
    last_run_at: str = ""
    last_success_at: str = ""
    last_status: str = "idle"
    last_error: str = ""
    last_result: Any = None
    running: bool = False


def _collect_result_errors(res: Any, *, prefix: str = "") -> list[str]:
    """Recursively collect failure signals from scheduler task payloads."""
    errs: list[str] = []
    if not isinstance(res, dict):
        return errs
    tag = f"{prefix}: " if prefix else ""
    if res.get("error"):
        errs.append(f"{tag}{res['error']}")
    for e in res.get("errors") or []:
        if e:
            errs.append(f"{tag}{e}")
    for key in ("results", "items"):
        for item in res.get(key) or []:
            if isinstance(item, dict) and item.get("status") == "error":
                errs.append(
                    f"{tag}{item.get('detail') or item.get('error') or item.get('name') or '子项失败'}"
                )
    for sub_key in ("auto_download", "rss_rules", "backfill", "cleanup"):
        sub_val = res.get(sub_key)
        if isinstance(sub_val, dict):
            sub_prefix = f"{prefix}.{sub_key}" if prefix else sub_key
            errs.extend(_collect_result_errors(sub_val, prefix=sub_prefix))
    if not errs and int(res.get("failed") or 0) > 0:
        errs.append(f"{tag}失败 {int(res['failed'])} 项")
    return errs


class BackgroundScheduler:
    """Run periodic sync/poll jobs safely in background executor threads."""

    def __init__(self) -> None:
        self._jobs: dict[str, ScheduledJob] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()

    def register(
        self,
        name: str,
        interval_seconds: int,
        fn: Callable[[], Any],
        *,
        manual_triggerable: bool = True,
        interval_fn: Callable[[], int] | None = None,
    ) -> None:
        self._jobs[name] = ScheduledJob(
            name=name,
            interval_seconds=max(1, int(interval_seconds)),
            fn=fn,
            manual_triggerable=bool(manual_triggerable),
            interval_fn=interval_fn,
        )
        self._locks[name] = asyncio.Lock()

    def has_job(self, name: str) -> bool:
        return name in self._jobs

    def can_trigger(self, name: str) -> bool:
        job = self._jobs.get(name)
        return bool(job and job.manual_triggerable)

    def get_interval(self, name: str) -> int:
        job = self._jobs[name]
        if job.interval_fn is not None:
            try:
                val = int(job.interval_fn())
                if val > 0:
                    job.interval_seconds = val
            except Exception:
                pass
        return max(1, int(job.interval_seconds))

    def set_interval(self, name: str, interval_seconds: int) -> None:
        job = self._jobs.get(name)
        if job is not None:
            job.interval_seconds = max(1, int(interval_seconds))

    async def run_now(self, name: str) -> Any:
        job = self._jobs[name]
        lock = self._locks[name]
        if lock.locked():
            return {"status": "already_running"}
        async with lock:
            job.running = True
            try:
                res = await asyncio.to_thread(job.fn)
                now_iso = utc_now_iso()
                job.last_run_at = now_iso
                errs = _collect_result_errors(res)
                if errs:
                    job.last_status = "warn"
                    job.last_error = redact_rss_secrets("; ".join(errs)[:240])
                elif isinstance(res, dict) and res.get("status") == "skipped":
                    job.last_status = "skipped"
                    job.last_error = str(res.get("reason") or "")[:240]
                else:
                    job.last_status = "ok"
                    job.last_error = ""
                    job.last_success_at = now_iso
                job.last_result = res
                return res
            except Exception as exc:
                job.last_run_at = utc_now_iso()
                job.last_status = "error"
                job.last_error = redact_rss_secrets(str(exc))[:240]
                logger.exception("后台任务 %s 失败", name)
                raise
            finally:
                job.running = False

    async def _loop(self, name: str, initial_delay: int) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=initial_delay)
            return
        except TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                await self.run_now(name)
            except Exception:
                pass
            interval = self.get_interval(name)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                return
            except TimeoutError:
                pass

    def start(self) -> None:
        self._stop_event.clear()
        delays = {
            "emby_sync": 5,
            "qb_watch": 3,
            "qb_manager": 10,
            "rss_poll": 12,
            "renamer": 15,
            "hotlist_sync": 25,
            "cd2_cleanup": 35,
            "upgrade_cleanup": 45,
        }
        for name in self._jobs:
            delay = delays.get(name, 15)
            self._tasks.append(asyncio.create_task(self._loop(name, delay)))

    async def stop(self) -> None:
        self._stop_event.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def status_snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "name": j.name,
                "interval_seconds": self.get_interval(j.name),
                "manual_triggerable": j.manual_triggerable,
                "running": j.running,
                "last_run_at": j.last_run_at,
                "last_success_at": j.last_success_at,
                "last_status": j.last_status,
                "last_error": j.last_error,
            }
            for j in self._jobs.values()
        ]
