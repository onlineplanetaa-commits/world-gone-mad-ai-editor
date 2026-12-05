"""Lightweight in-process background search job manager for single-worker Flask/Gunicorn.

Separates heavy multi-source discovery from HTTP request handlers so Gunicorn never hits
WORKER TIMEOUT / HTTP 502, deduplicates identical concurrent/recent searches, caps active
background search tasks to protect Free Render RAM, and serves polling/result lookups fast.
"""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional


class SearchQueueBusyError(RuntimeError):
    """Raised when the background search queue is already saturated."""


class SearchJobManager:
    """Thread-safe bounded job queue with duplicate-search coalescing."""

    def __init__(
        self,
        *,
        max_concurrent: int = 1,
        max_queued: int = 4,
        completed_ttl_seconds: float = 1800.0,
        reuse_completed_seconds: float = 20.0,
        max_history: int = 30,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.max_queued = max(1, int(max_queued))
        self.completed_ttl_seconds = float(completed_ttl_seconds)
        self.reuse_completed_seconds = float(reuse_completed_seconds)
        self.max_history = max(5, int(max_history))

        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_concurrent,
            thread_name_prefix="wgm-search-job",
        )

    def _prune_locked(self, now_mono: float) -> None:
        expired_ids = [
            jid
            for jid, job in self._jobs.items()
            if job["status"] in ("completed", "failed")
            and job["finished_at"] is not None
            and (now_mono - job["finished_at"]) > self.completed_ttl_seconds
        ]
        for jid in expired_ids:
            self._jobs.pop(jid, None)

        if len(self._jobs) > self.max_history:
            finished = sorted(
                (
                    (job["finished_at"] or job["created_at"], jid)
                    for jid, job in self._jobs.items()
                    if job["status"] in ("completed", "failed")
                )
            )
            excess = len(self._jobs) - self.max_history
            for _, jid in finished[:excess]:
                self._jobs.pop(jid, None)

    @staticmethod
    def _snapshot_locked(job: dict[str, Any], now_mono: float) -> dict[str, Any]:
        end_ref = job["finished_at"] if job["finished_at"] is not None else now_mono
        elapsed = round(max(0.0, end_ref - job["created_at"]), 1)
        return {
            "job_id": job["job_id"],
            "kind": job["kind"],
            "job_key": job["job_key"],
            "status": job["status"],
            "params": dict(job["params"]),
            "requested_limit": job["requested_limit"],
            "elapsed_seconds": elapsed,
            "result": job["result"],
            "error": job["error"],
        }

    def _submit(
        self,
        *,
        kind: str,
        job_key: tuple[Any, ...],
        params: dict[str, Any],
        requested_limit: int,
        runner_fn: Callable[[], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        now_mono = time.monotonic()
        with self._lock:
            self._prune_locked(now_mono)

            # 1. Coalesce identical active (queued/running) or very recently completed searches
            for job in self._jobs.values():
                if job["job_key"] != job_key:
                    continue
                if job["status"] in ("queued", "running"):
                    return self._snapshot_locked(job, now_mono), True
                if (
                    job["status"] == "completed"
                    and job["finished_at"] is not None
                    and (now_mono - job["finished_at"]) <= self.reuse_completed_seconds
                ):
                    return self._snapshot_locked(job, now_mono), True

            # 2. Enforce strict concurrency + queue cap to prevent Free Render OOM / pileup
            pending_count = sum(1 for j in self._jobs.values() if j["status"] in ("queued", "running"))
            if pending_count >= (self.max_concurrent + self.max_queued):
                raise SearchQueueBusyError(
                    "Search queue is currently busy with active research tasks. Please wait a moment and check again."
                )

            job_id = uuid.uuid4().hex[:12]
            job = {
                "job_id": job_id,
                "kind": kind,
                "job_key": job_key,
                "status": "queued",
                "created_at": now_mono,
                "started_at": None,
                "finished_at": None,
                "params": dict(params),
                "requested_limit": requested_limit,
                "result": None,
                "error": None,
            }
            self._jobs[job_id] = job
            snap = self._snapshot_locked(job, now_mono)

        def _worker() -> None:
            with self._lock:
                cur = self._jobs.get(job_id)
                if cur is None:
                    return
                cur["status"] = "running"
                cur["started_at"] = time.monotonic()

            try:
                payload = runner_fn()
                done_ts = time.monotonic()
                with self._lock:
                    cur = self._jobs.get(job_id)
                    if cur is not None:
                        cur["status"] = "completed"
                        cur["finished_at"] = done_ts
                        cur["result"] = payload
            except Exception as exc:  # pragma: no cover - safety net so worker never crashes
                done_ts = time.monotonic()
                with self._lock:
                    cur = self._jobs.get(job_id)
                    if cur is not None:
                        cur["status"] = "failed"
                        cur["finished_at"] = done_ts
                        cur["error"] = f"{type(exc).__name__}: {str(exc)[:240]}"

        self._executor.submit(_worker)
        return snap, False

    def submit_search(
        self,
        runner_fn: Callable[[], dict[str, Any]],
        *,
        category: str,
        region: str,
        gl: str,
        hl: str,
        period: str,
        date_from: str,
        date_to: str,
        limit: int,
    ) -> tuple[dict[str, Any], bool]:
        job_key = ("search", category, gl, hl, period, date_from, date_to)
        params = {
            "category": category,
            "region": region,
            "gl": gl,
            "hl": hl,
            "period": period,
            "date_from": date_from,
            "date_to": date_to,
        }
        return self._submit(
            kind="search",
            job_key=job_key,
            params=params,
            requested_limit=limit,
            runner_fn=runner_fn,
        )

    def submit_daily(
        self,
        runner_fn: Callable[[], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        return self._submit(
            kind="daily",
            job_key=("daily",),
            params={"mode": "daily_shortlist"},
            requested_limit=15,
            runner_fn=runner_fn,
        )

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        now_mono = time.monotonic()
        with self._lock:
            self._prune_locked(now_mono)
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return self._snapshot_locked(job, now_mono)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "running": sum(1 for j in self._jobs.values() if j["status"] == "running"),
                "queued": sum(1 for j in self._jobs.values() if j["status"] == "queued"),
                "total_jobs": len(self._jobs),
            }

    def shutdown(self, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=True)
