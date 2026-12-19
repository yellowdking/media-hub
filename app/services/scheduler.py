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
    last_run_at: str = ""
    last_status: str = "idle"
    last_error: str = ""
    last_result: Any = None
    running: bool = False


class BackgroundScheduler:
    """Run periodic sync/poll jobs safely in background executor threads."""

    def __init__(self) -> None:
        self._jobs: dict[str, ScheduledJob] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()

    def register(self, name: str, interval_seconds: int, fn: Callable[[], Any]) -> None:
        self._jobs[name] = ScheduledJob(name=name, interval_seconds=interval_seconds, fn=fn)
        self._locks[name] = asyncio.Lock()

    async def run_now(self, name: str) -> Any:
        job = self._jobs[name]
        lock = self._locks[name]
        if lock.locked():
            return {"status": "already_running"}
        async with lock:
            job.running = True
            try:
                res = await asyncio.to_thread(job.fn)
                job.last_run_at = utc_now_iso()
                errs: list[str] = []
                if isinstance(res, dict):
                    if res.get("error"):
                        errs.append(str(res["error"]))
                    for e in res.get("errors") or []:
                        if e:
                            errs.append(str(e))
                    for item in res.get("results") or []:
                        if isinstance(item, dict) and item.get("status") == "error":
                            errs.append(str(item.get("detail") or item.get("error") or item.get("name") or "子项失败"))
                    if not errs and int(res.get("failed") or 0) > 0:
                        errs.append(f"失败 {int(res['failed'])} 项")
                if errs:
                    job.last_status = "warn"
                    job.last_error = redact_rss_secrets("; ".join(errs)[:240])
                else:
                    job.last_status = "ok"
                    job.last_error = ""
                job.last_result = res
                return res
            except Exception as exc:
                job.last_run_at = utc_now_iso()
                job.last_status = "error"
                job.last_error = str(exc)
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
            interval = self._jobs[name].interval_seconds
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
                "interval_seconds": j.interval_seconds,
                "running": j.running,
                "last_run_at": j.last_run_at,
                "last_status": j.last_status,
                "last_error": j.last_error,
            }
            for j in self._jobs.values()
        ]
