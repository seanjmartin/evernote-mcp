# Copyright (c) 2026 Sean Martin. MIT License. See LICENSE file.
"""
Persistent write queue for Evernote API operations.

All write operations (create, update, delete notes; manage tags; add
attachments) go through this queue. Operations are paced to stay within
Evernote's rate limits. If a rate limit is hit, the queue pauses for the
server-specified duration. The queue is persisted to a JSON file so
pending operations survive server restarts.

Hybrid approach:
  - Normal flow (Option C): All writes paced through queue
  - Try immediate execution when queue is empty and not rate-limited
  - Rate limit fallback (Option B): Pause + persist on rate limit
"""

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

DEFAULT_PACE_SECONDS = 10  # Seconds between write API calls
MAX_COMPLETED_JOBS = 50    # Retain last N completed/failed jobs for history


class WriteQueue:
    """Persistent, paced write queue for Evernote API operations.

    Usage:
        queue = WriteQueue("/path/to/queue.json", pace_seconds=10)
        queue.set_executor(my_executor_fn)
        queue.start()

        # Submit a write operation
        result = queue.submit("create_note", {"title": "Hello", ...})
        # Returns immediately: either the result (if executed inline)
        # or {"queued": True, "job_id": "abc123", ...}

        # Check on queued jobs
        status = queue.get_jobs(job_id="abc123")

        queue.stop()
    """

    def __init__(self, queue_file: str, pace_seconds: float = DEFAULT_PACE_SECONDS):
        self._queue_file = queue_file
        self._pace_seconds = pace_seconds
        self._jobs: list[dict] = []
        self._lock = threading.Lock()
        self._paused_until: float = 0
        self._last_api_call: float = 0
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._executor: Optional[Callable] = None

    def set_executor(self, executor: Callable[[str, dict], dict]):
        """Set the function that executes queued jobs.

        Args:
            executor: Callable(operation_name, params_dict) -> result_dict.
                      Should raise RateLimitError on rate limits,
                      RTEConflictError on RTE conflicts, or other
                      exceptions on failure.
        """
        self._executor = executor

    def start(self):
        """Load persisted queue and start the background processor."""
        self._load()
        self._running = True
        self._thread = threading.Thread(
            target=self._process_loop, daemon=True, name="evernote-write-queue"
        )
        self._thread.start()
        pending = sum(1 for j in self._jobs if j["status"] in ("pending", "processing"))
        if pending:
            logger.info("[QUEUE] Resumed with %d pending job(s)", pending)
        else:
            logger.info("[QUEUE] Started (pace: %ds between writes)", self._pace_seconds)

    def stop(self):
        """Stop the background processor and persist state."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        self._save()
        logger.info("[QUEUE] Stopped")

    def submit(self, operation: str, params: dict) -> dict:
        """Submit a write operation. Returns immediately.

        If the queue is empty, not rate-limited, and pacing allows it,
        executes the operation immediately and returns the result.
        Otherwise queues the operation for background processing.

        Args:
            operation: Operation name (e.g. "create_note", "update_note").
            params: Dict of operation parameters (must be JSON-serializable).

        Returns:
            On immediate execution: the operation result dict.
            On queuing: {"success": True, "queued": True, "job_id": "...", ...}
        """
        if not self._executor:
            raise RuntimeError("WriteQueue executor not set")

        # Import here to avoid circular imports at module level
        from evernote_client import RateLimitError

        with self._lock:
            has_pending = any(
                j["status"] in ("pending", "processing") for j in self._jobs
            )
            is_paused = time.time() < self._paused_until
            pace_ok = time.time() >= self._last_api_call + self._pace_seconds

        # Try immediate execution if conditions are right
        if not has_pending and not is_paused and pace_ok:
            try:
                result = self._executor(operation, params)
                with self._lock:
                    self._last_api_call = time.time()
                self._record_completed(operation, params, result)
                return result
            except RateLimitError as e:
                # Rate limited during immediate execution — queue it
                with self._lock:
                    self._paused_until = time.time() + e.retry_after
                job_id = self._enqueue(operation, params)
                minutes = e.retry_after // 60
                return {
                    "success": True,
                    "queued": True,
                    "job_id": job_id,
                    "message": f"Rate limited. Queued — will retry in ~{minutes}m.",
                    "retry_after_seconds": e.retry_after,
                }
            # Non-rate-limit errors propagate to caller for immediate feedback

        # Can't execute immediately — queue it
        job_id = self._enqueue(operation, params)
        reason = []
        if has_pending:
            pending_count = sum(
                1 for j in self._jobs if j["status"] == "pending"
            )
            reason.append(f"{pending_count} job(s) ahead in queue")
        if is_paused:
            remaining = int(self._paused_until - time.time())
            reason.append(f"rate limit pause ({remaining}s remaining)")
        if not pace_ok:
            remaining = int(
                self._last_api_call + self._pace_seconds - time.time()
            )
            reason.append(f"pacing ({remaining}s until next slot)")

        return {
            "success": True,
            "queued": True,
            "job_id": job_id,
            "message": f"Queued. {'; '.join(reason)}." if reason else "Queued.",
            "queue_position": sum(
                1 for j in self._jobs if j["status"] == "pending"
            ),
        }

    def get_jobs(self, job_id: str = "", status: str = "") -> dict:
        """Get queue status and job details.

        Args:
            job_id: Filter to a specific job (empty = all jobs).
            status: Filter by status: pending, processing, completed, failed.

        Returns:
            Dict with jobs list and queue health info.
        """
        with self._lock:
            jobs = list(self._jobs)

        if job_id:
            jobs = [j for j in jobs if j["id"] == job_id]
        if status:
            jobs = [j for j in jobs if j["status"] == status]

        # Strip large data_base64 from job params for display
        display_jobs = []
        for j in jobs:
            j_copy = dict(j)
            if "params" in j_copy and isinstance(j_copy["params"], dict):
                params_copy = dict(j_copy["params"])
                if "data_base64" in params_copy and params_copy["data_base64"]:
                    params_copy["data_base64"] = f"<{len(params_copy['data_base64'])} chars>"
                j_copy["params"] = params_copy
            display_jobs.append(j_copy)

        is_paused = time.time() < self._paused_until
        pause_remaining = (
            max(0, int(self._paused_until - time.time())) if is_paused else 0
        )

        return {
            "jobs": display_jobs,
            "count": len(display_jobs),
            "summary": {
                "pending": sum(1 for j in self._jobs if j["status"] == "pending"),
                "processing": sum(
                    1 for j in self._jobs if j["status"] == "processing"
                ),
                "completed": sum(
                    1 for j in self._jobs if j["status"] == "completed"
                ),
                "failed": sum(1 for j in self._jobs if j["status"] == "failed"),
            },
            "paused": is_paused,
            "pause_remaining_seconds": pause_remaining,
            "pace_seconds": self._pace_seconds,
        }

    def clear_completed(self) -> int:
        """Remove all completed and failed jobs from history.

        Returns:
            Number of jobs removed.
        """
        with self._lock:
            before = len(self._jobs)
            self._jobs = [
                j for j in self._jobs
                if j["status"] in ("pending", "processing")
            ]
            removed = before - len(self._jobs)
            if removed:
                self._save()
        return removed

    # ── Internal ─────────────────────────────────────────────────────

    def _enqueue(self, operation: str, params: dict) -> str:
        """Add a job to the queue and persist. Returns job ID."""
        job_id = uuid.uuid4().hex[:8]
        job = {
            "id": job_id,
            "operation": operation,
            "params": params,
            "status": "pending",
            "queued_at": datetime.now().isoformat(),
            "started_at": None,
            "completed_at": None,
            "result": None,
            "error": None,
            "error_type": None,
        }
        with self._lock:
            self._jobs.append(job)
            self._save()
        logger.info("[QUEUE] Enqueued %s as job %s", operation, job_id)
        return job_id

    def _record_completed(self, operation: str, params: dict, result: dict):
        """Record an immediately-executed operation in history."""
        now = datetime.now().isoformat()
        # Strip large binary data from persisted params
        clean_params = {
            k: v for k, v in params.items()
            if k != "data_base64"
        }
        job = {
            "id": uuid.uuid4().hex[:8],
            "operation": operation,
            "params": clean_params,
            "status": "completed",
            "queued_at": now,
            "started_at": now,
            "completed_at": now,
            "result": result,
            "error": None,
            "error_type": None,
        }
        with self._lock:
            self._jobs.append(job)
            self._prune_old_jobs()
            self._save()

    def _process_loop(self):
        """Background thread: process queued jobs at a paced rate."""
        from evernote_client import RateLimitError, RTEConflictError

        while self._running:
            now = time.time()

            # Rate limit pause
            if now < self._paused_until:
                remaining = int(self._paused_until - now)
                if remaining > 0 and remaining % 60 == 0:
                    logger.info(
                        "[QUEUE] Rate limit pause: %dm remaining", remaining // 60
                    )
                time.sleep(1)
                continue

            # Pacing: wait if too soon after last API call
            if now < self._last_api_call + self._pace_seconds:
                time.sleep(0.5)
                continue

            # Get next pending job
            job = None
            with self._lock:
                for j in self._jobs:
                    if j["status"] == "pending":
                        j["status"] = "processing"
                        j["started_at"] = datetime.now().isoformat()
                        job = j
                        break
                if job:
                    self._save()

            if not job:
                time.sleep(1)
                continue

            # Execute
            logger.info(
                "[QUEUE] Processing job %s: %s", job["id"], job["operation"]
            )
            try:
                result = self._executor(job["operation"], job["params"])
                with self._lock:
                    job["status"] = "completed"
                    job["completed_at"] = datetime.now().isoformat()
                    job["result"] = result
                    self._last_api_call = time.time()
                    self._prune_old_jobs()
                    self._save()
                logger.info("[QUEUE] Job %s completed", job["id"])

            except RateLimitError as e:
                with self._lock:
                    job["status"] = "pending"
                    job["started_at"] = None
                    self._paused_until = time.time() + e.retry_after
                    self._save()
                logger.warning(
                    "[QUEUE] Rate limited — pausing for %ds. Job %s re-queued.",
                    e.retry_after, job["id"],
                )

            except RTEConflictError as e:
                with self._lock:
                    job["status"] = "failed"
                    job["completed_at"] = datetime.now().isoformat()
                    job["error"] = str(e)
                    job["error_type"] = "RTE_CONFLICT"
                    self._save()
                logger.warning("[QUEUE] Job %s failed: RTE conflict", job["id"])

            except Exception as e:
                with self._lock:
                    job["status"] = "failed"
                    job["completed_at"] = datetime.now().isoformat()
                    job["error"] = str(e)
                    job["error_type"] = "ERROR"
                    self._save()
                logger.error("[QUEUE] Job %s failed: %s", job["id"], e)

    def _prune_old_jobs(self):
        """Keep only the last MAX_COMPLETED_JOBS finished jobs."""
        done = [j for j in self._jobs if j["status"] in ("completed", "failed")]
        if len(done) > MAX_COMPLETED_JOBS:
            done.sort(key=lambda j: j.get("completed_at", ""), reverse=True)
            remove_ids = {j["id"] for j in done[MAX_COMPLETED_JOBS:]}
            self._jobs = [j for j in self._jobs if j["id"] not in remove_ids]

    def _load(self):
        """Load queue state from persistent file."""
        if not os.path.exists(self._queue_file):
            return
        try:
            with open(self._queue_file) as f:
                data = json.load(f)
            self._jobs = data.get("jobs", [])
            self._paused_until = data.get("paused_until", 0)
            # Reset any "processing" jobs to "pending" (server restarted mid-execution)
            for j in self._jobs:
                if j["status"] == "processing":
                    j["status"] = "pending"
                    j["started_at"] = None
            logger.info(
                "[QUEUE] Loaded %d jobs from %s", len(self._jobs), self._queue_file
            )
        except (json.JSONDecodeError, KeyError) as e:
            logger.warning("[QUEUE] Failed to load queue file: %s", e)
            self._jobs = []

    def _save(self):
        """Persist queue state to file."""
        try:
            data = {
                "jobs": self._jobs,
                "paused_until": self._paused_until,
                "saved_at": datetime.now().isoformat(),
            }
            with open(self._queue_file, "w") as f:
                json.dump(data, f, indent=2, default=str)
        except Exception as e:
            logger.error("[QUEUE] Failed to save queue: %s", e)
