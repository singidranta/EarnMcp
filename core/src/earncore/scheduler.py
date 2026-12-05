"""Periodic background tasks for modules (data collectors, scanners, watchers)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

log = logging.getLogger("earnmcp.scheduler")


@dataclass
class Job:
    name: str
    fn: Callable[[], Awaitable[None]]
    interval: float
    run_at_start: bool = True
    last_run: datetime | None = None
    last_error: str | None = None
    runs: int = 0


class Scheduler:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self._tasks: list[asyncio.Task] = []

    def add(self, name: str, fn: Callable[[], Awaitable[None]], interval: float,
            run_at_start: bool = True) -> None:
        if name in self.jobs:
            raise ValueError(f"job {name} already exists")
        self.jobs[name] = Job(name, fn, max(interval, 1.0), run_at_start)

    def remove_prefix(self, prefix: str) -> None:
        for k in [k for k in self.jobs if k.startswith(prefix)]:
            del self.jobs[k]

    def start(self) -> None:
        for job in self.jobs.values():
            self._tasks.append(asyncio.create_task(self._loop(job), name=f"job:{job.name}"))

    def spawn(self, name: str, coro: Awaitable[None]) -> None:
        """Long-running task (e.g. a poller) owned by the scheduler."""
        self._tasks.append(asyncio.create_task(coro, name=name))  # type: ignore[arg-type]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _loop(self, job: Job) -> None:
        if not job.run_at_start:
            await asyncio.sleep(job.interval)
        failures = 0
        while True:
            try:
                await job.fn()
                job.last_error, failures = None, 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                failures += 1
                job.last_error = f"{type(e).__name__}: {e}"
                log.exception("job %s failed", job.name)
            job.runs += 1
            job.last_run = datetime.now(timezone.utc)
            await asyncio.sleep(job.interval * min(2 ** failures, 16) if failures else job.interval)

    def status(self) -> list[dict]:
        return [{"name": j.name, "interval_s": j.interval, "runs": j.runs,
                 "last_run": j.last_run.isoformat() if j.last_run else None,
                 "last_error": j.last_error} for j in self.jobs.values()]
