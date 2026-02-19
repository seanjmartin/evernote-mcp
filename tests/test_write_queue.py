"""Comprehensive tests for the WriteQueue module.

Tests cover: immediate execution, queuing, background processing,
persistence, management/filtering, and pruning.
"""

import json
import time

import pytest

from evernote_client import RateLimitError, RTEConflictError
from write_queue import MAX_COMPLETED_JOBS, WriteQueue


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_executor(return_value=None):
    """Return a simple executor that records calls and returns a fixed dict."""
    if return_value is None:
        return_value = {"success": True, "guid": "note-abc"}
    calls = []

    def executor(operation, params):
        calls.append((operation, params))
        return return_value

    executor.calls = calls
    return executor


def _make_failing_executor(exc):
    """Return an executor that always raises *exc*."""
    def executor(operation, params):
        raise exc
    return executor


# ===================================================================
# submit() -- immediate execution
# ===================================================================

@pytest.mark.unit
class TestSubmitImmediate:
    """Tests for submit() when conditions allow immediate execution."""

    def test_immediate_execution_when_queue_empty_and_pacing_ok(
        self, write_queue_file
    ):
        """1. Queue empty, not paused, pacing OK -> executor called,
        result returned directly."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        executor = _make_executor({"success": True, "guid": "n-1"})
        queue.set_executor(executor)

        result = queue.submit("create_note", {"title": "Hello"})

        assert result == {"success": True, "guid": "n-1"}
        assert len(executor.calls) == 1
        assert executor.calls[0] == ("create_note", {"title": "Hello"})

    def test_rate_limit_during_immediate_queues_job(self, write_queue_file):
        """2. Executor raises RateLimitError -> job queued, paused_until
        set, returns queued dict with retry_after_seconds."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(_make_failing_executor(RateLimitError(120)))

        result = queue.submit("update_note", {"guid": "n-1"})

        assert result["queued"] is True
        assert result["success"] is True
        assert "job_id" in result
        assert result["retry_after_seconds"] == 120
        # paused_until should be set ~120s in the future
        assert queue._paused_until > time.time()

    def test_non_rate_limit_error_propagates(self, write_queue_file):
        """3. Executor raises non-RateLimitError (ValueError) -> error
        propagates to caller (not queued)."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(_make_failing_executor(ValueError("bad param")))

        with pytest.raises(ValueError, match="bad param"):
            queue.submit("create_note", {"title": ""})

        # Nothing should be queued
        with queue._lock:
            assert len(queue._jobs) == 0

    def test_rte_conflict_propagates(self, write_queue_file):
        """4. RTEConflictError propagates to caller (not queued)."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(
            _make_failing_executor(RTEConflictError(guid="note-xyz"))
        )

        with pytest.raises(RTEConflictError):
            queue.submit("update_note", {"guid": "note-xyz", "content": "x"})

        with queue._lock:
            assert len(queue._jobs) == 0


# ===================================================================
# submit() -- queuing
# ===================================================================

@pytest.mark.unit
class TestSubmitQueuing:
    """Tests for submit() when the job must be queued."""

    def test_queued_when_pending_jobs_exist(self, write_queue_file):
        """5. When queue has pending jobs -> new job queued."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        executor = _make_executor()
        queue.set_executor(executor)

        # Manually inject a pending job
        with queue._lock:
            queue._jobs.append({
                "id": "existing",
                "operation": "delete_note",
                "params": {"guid": "n-old"},
                "status": "pending",
                "queued_at": "2026-01-01T00:00:00",
                "started_at": None,
                "completed_at": None,
                "result": None,
                "error": None,
                "error_type": None,
            })

        result = queue.submit("create_note", {"title": "New"})

        assert result["queued"] is True
        assert result["success"] is True
        assert "job_id" in result
        # Executor should NOT have been called (deferred to background)
        assert len(executor.calls) == 0

    def test_queued_when_paused(self, write_queue_file):
        """6. When queue is paused -> job queued."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(_make_executor())

        # Simulate pause
        queue._paused_until = time.time() + 300

        result = queue.submit("create_note", {"title": "Paused"})

        assert result["queued"] is True
        assert "rate limit pause" in result.get("message", "")

    def test_queued_when_pacing_not_ready(self, write_queue_file):
        """7. When pacing not ready (last API call too recent) -> job queued."""
        queue = WriteQueue(write_queue_file, pace_seconds=60)
        queue.set_executor(_make_executor())

        # Simulate a recent API call
        queue._last_api_call = time.time()

        result = queue.submit("create_note", {"title": "Paced"})

        assert result["queued"] is True
        assert "pacing" in result.get("message", "")


# ===================================================================
# Background processing
# ===================================================================

@pytest.mark.unit
class TestBackgroundProcessing:
    """Tests for the background _process_loop thread."""

    def test_background_processes_enqueued_job(self, write_queue_file):
        """8. Enqueue a job, start queue, wait -> job completes."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        executor = _make_executor({"success": True, "guid": "bg-1"})
        queue.set_executor(executor)

        # Enqueue via the internal method (bypassing immediate exec)
        job_id = queue._enqueue("create_note", {"title": "BG"})

        queue.start()
        try:
            time.sleep(0.5)

            with queue._lock:
                job = next(j for j in queue._jobs if j["id"] == job_id)
                assert job["status"] == "completed"
                assert job["result"] == {"success": True, "guid": "bg-1"}

            assert len(executor.calls) == 1
        finally:
            queue.stop()

    def test_background_rate_limit_resets_to_pending(self, write_queue_file):
        """9. Executor raises RateLimitError during background processing ->
        job resets to pending."""
        call_count = 0

        def flaky_executor(operation, params):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RateLimitError(1)  # 1-second pause
            return {"success": True}

        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(flaky_executor)

        job_id = queue._enqueue("create_note", {"title": "Retry"})

        queue.start()
        try:
            # Wait briefly for first attempt + rate limit pause + retry
            time.sleep(0.3)

            # After the first attempt, the job should be pending again
            # and the queue should be paused
            with queue._lock:
                job = next(j for j in queue._jobs if j["id"] == job_id)
                # It should either be pending (waiting for pause) or
                # completed (if the pause+retry already happened)
                assert job["status"] in ("pending", "completed")

            # Wait long enough for the 1s pause to expire and retry to succeed
            time.sleep(1.5)

            with queue._lock:
                job = next(j for j in queue._jobs if j["id"] == job_id)
                assert job["status"] == "completed"
        finally:
            queue.stop()

    def test_background_rte_conflict_marks_failed(self, write_queue_file):
        """10. Executor raises RTEConflictError during background processing ->
        job marked failed with error_type='RTE_CONFLICT'."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(
            _make_failing_executor(RTEConflictError(guid="note-rte"))
        )

        job_id = queue._enqueue("update_note", {"guid": "note-rte"})

        queue.start()
        try:
            time.sleep(0.5)

            with queue._lock:
                job = next(j for j in queue._jobs if j["id"] == job_id)
                assert job["status"] == "failed"
                assert job["error_type"] == "RTE_CONFLICT"
                assert "Real-Time Editing" in job["error"]
        finally:
            queue.stop()

    def test_background_generic_exception_marks_failed(self, write_queue_file):
        """11. Executor raises generic Exception -> job marked failed with
        error_type='ERROR'."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(
            _make_failing_executor(RuntimeError("connection timeout"))
        )

        job_id = queue._enqueue("delete_note", {"guid": "note-del"})

        queue.start()
        try:
            time.sleep(0.5)

            with queue._lock:
                job = next(j for j in queue._jobs if j["id"] == job_id)
                assert job["status"] == "failed"
                assert job["error_type"] == "ERROR"
                assert "connection timeout" in job["error"]
        finally:
            queue.stop()


# ===================================================================
# Persistence
# ===================================================================

@pytest.mark.unit
class TestPersistence:
    """Tests for queue save/load to JSON file."""

    def test_submit_persists_to_file(self, write_queue_file):
        """12. Submit a job -> queue file exists and contains the job JSON."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        executor = _make_executor({"success": True})
        queue.set_executor(executor)

        queue.submit("create_note", {"title": "Persist"})

        # The immediate execution records a completed job and saves
        assert json.loads(open(write_queue_file).read())
        with open(write_queue_file) as f:
            data = json.load(f)
        assert "jobs" in data
        assert len(data["jobs"]) == 1
        assert data["jobs"][0]["status"] == "completed"
        assert data["jobs"][0]["operation"] == "create_note"

    def test_load_restores_jobs(self, write_queue_file):
        """13. Load queue from file -> jobs restored correctly."""
        # Write a queue file manually
        saved = {
            "jobs": [
                {
                    "id": "job-1",
                    "operation": "create_note",
                    "params": {"title": "Loaded"},
                    "status": "pending",
                    "queued_at": "2026-01-01T00:00:00",
                    "started_at": None,
                    "completed_at": None,
                    "result": None,
                    "error": None,
                    "error_type": None,
                },
                {
                    "id": "job-2",
                    "operation": "delete_note",
                    "params": {"guid": "n-2"},
                    "status": "completed",
                    "queued_at": "2026-01-01T00:00:00",
                    "started_at": "2026-01-01T00:00:01",
                    "completed_at": "2026-01-01T00:00:02",
                    "result": {"success": True},
                    "error": None,
                    "error_type": None,
                },
            ],
            "paused_until": 0,
        }
        with open(write_queue_file, "w") as f:
            json.dump(saved, f)

        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._load()

        assert len(queue._jobs) == 2
        assert queue._jobs[0]["id"] == "job-1"
        assert queue._jobs[0]["status"] == "pending"
        assert queue._jobs[1]["id"] == "job-2"
        assert queue._jobs[1]["status"] == "completed"

    def test_processing_status_resets_to_pending_on_load(self, write_queue_file):
        """14. Job with status 'processing' resets to 'pending' on load
        (server restart recovery)."""
        saved = {
            "jobs": [
                {
                    "id": "job-mid",
                    "operation": "update_note",
                    "params": {"guid": "n-mid"},
                    "status": "processing",
                    "queued_at": "2026-01-01T00:00:00",
                    "started_at": "2026-01-01T00:00:05",
                    "completed_at": None,
                    "result": None,
                    "error": None,
                    "error_type": None,
                },
            ],
            "paused_until": 0,
        }
        with open(write_queue_file, "w") as f:
            json.dump(saved, f)

        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._load()

        assert queue._jobs[0]["status"] == "pending"
        assert queue._jobs[0]["started_at"] is None


# ===================================================================
# Management / get_jobs / clear_completed
# ===================================================================

@pytest.mark.unit
class TestManagement:
    """Tests for get_jobs filtering and clear_completed."""

    def _populated_queue(self, write_queue_file):
        """Helper: create a queue with jobs in various states."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._jobs = [
            {
                "id": "p1",
                "operation": "create_note",
                "params": {"title": "Pending"},
                "status": "pending",
                "queued_at": "2026-01-01T00:00:00",
                "started_at": None,
                "completed_at": None,
                "result": None,
                "error": None,
                "error_type": None,
            },
            {
                "id": "c1",
                "operation": "update_note",
                "params": {"guid": "n-1"},
                "status": "completed",
                "queued_at": "2026-01-01T00:00:00",
                "started_at": "2026-01-01T00:00:01",
                "completed_at": "2026-01-01T00:00:02",
                "result": {"success": True},
                "error": None,
                "error_type": None,
            },
            {
                "id": "f1",
                "operation": "delete_note",
                "params": {"guid": "n-2"},
                "status": "failed",
                "queued_at": "2026-01-01T00:00:00",
                "started_at": "2026-01-01T00:00:03",
                "completed_at": "2026-01-01T00:00:04",
                "result": None,
                "error": "timeout",
                "error_type": "ERROR",
            },
        ]
        return queue

    def test_clear_completed_removes_completed_and_failed(self, write_queue_file):
        """15. clear_completed removes completed and failed jobs, keeps pending."""
        queue = self._populated_queue(write_queue_file)

        removed = queue.clear_completed()

        assert removed == 2
        assert len(queue._jobs) == 1
        assert queue._jobs[0]["id"] == "p1"
        assert queue._jobs[0]["status"] == "pending"

    def test_get_jobs_filters_by_job_id(self, write_queue_file):
        """16. get_jobs filters by job_id."""
        queue = self._populated_queue(write_queue_file)

        result = queue.get_jobs(job_id="c1")

        assert result["count"] == 1
        assert result["jobs"][0]["id"] == "c1"

    def test_get_jobs_filters_by_status(self, write_queue_file):
        """17. get_jobs filters by status."""
        queue = self._populated_queue(write_queue_file)

        result = queue.get_jobs(status="failed")

        assert result["count"] == 1
        assert result["jobs"][0]["id"] == "f1"

    def test_get_jobs_strips_data_base64(self, write_queue_file):
        """18. get_jobs strips data_base64 from display."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._jobs = [
            {
                "id": "att1",
                "operation": "add_attachment",
                "params": {
                    "note_guid": "n-1",
                    "data_base64": "A" * 10000,
                    "filename": "photo.jpg",
                    "mime_type": "image/jpeg",
                },
                "status": "pending",
                "queued_at": "2026-01-01T00:00:00",
                "started_at": None,
                "completed_at": None,
                "result": None,
                "error": None,
                "error_type": None,
            },
        ]

        result = queue.get_jobs()

        job_params = result["jobs"][0]["params"]
        assert job_params["data_base64"] == "<10000 chars>"
        # Other params preserved
        assert job_params["filename"] == "photo.jpg"


# ===================================================================
# Pruning
# ===================================================================

@pytest.mark.unit
class TestPruning:
    """Tests for _prune_old_jobs."""

    def test_prune_when_over_max_completed(self, write_queue_file):
        """19. When more than MAX_COMPLETED_JOBS completed jobs, oldest pruned."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)

        # Create MAX_COMPLETED_JOBS + 10 completed jobs with ascending timestamps
        for i in range(MAX_COMPLETED_JOBS + 10):
            queue._jobs.append({
                "id": f"job-{i:04d}",
                "operation": "create_note",
                "params": {"title": f"Note {i}"},
                "status": "completed",
                "queued_at": f"2026-01-01T00:{i:02d}:00",
                "started_at": f"2026-01-01T00:{i:02d}:01",
                "completed_at": f"2026-01-01T{i // 60:02d}:{i % 60:02d}:02",
                "result": {"success": True},
                "error": None,
                "error_type": None,
            })

        # Also add a pending job that should NOT be pruned
        queue._jobs.append({
            "id": "pending-keep",
            "operation": "update_note",
            "params": {"guid": "n-keep"},
            "status": "pending",
            "queued_at": "2026-01-02T00:00:00",
            "started_at": None,
            "completed_at": None,
            "result": None,
            "error": None,
            "error_type": None,
        })

        total_before = len(queue._jobs)

        with queue._lock:
            queue._prune_old_jobs()

        completed = [j for j in queue._jobs if j["status"] == "completed"]
        pending = [j for j in queue._jobs if j["status"] == "pending"]

        assert len(completed) == MAX_COMPLETED_JOBS
        assert len(pending) == 1
        assert pending[0]["id"] == "pending-keep"

        # The oldest 10 should have been removed
        remaining_ids = {j["id"] for j in completed}
        for i in range(10):
            assert f"job-{i:04d}" not in remaining_ids
        # The newest should still be present
        for i in range(MAX_COMPLETED_JOBS + 10 - MAX_COMPLETED_JOBS, MAX_COMPLETED_JOBS + 10):
            assert f"job-{i:04d}" in remaining_ids


# ===================================================================
# Edge cases / misc
# ===================================================================

@pytest.mark.unit
class TestEdgeCases:
    """Miscellaneous edge-case tests."""

    def test_submit_without_executor_raises(self, write_queue_file):
        """submit() raises RuntimeError if executor not set."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)

        with pytest.raises(RuntimeError, match="executor not set"):
            queue.submit("create_note", {"title": "No executor"})

    def test_get_jobs_summary_counts(self, write_queue_file):
        """get_jobs returns accurate summary counts across all states."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._jobs = [
            {"id": "a", "status": "pending", "operation": "x", "params": {}},
            {"id": "b", "status": "pending", "operation": "x", "params": {}},
            {"id": "c", "status": "processing", "operation": "x", "params": {}},
            {"id": "d", "status": "completed", "operation": "x", "params": {}},
            {"id": "e", "status": "failed", "operation": "x", "params": {}},
            {"id": "f", "status": "failed", "operation": "x", "params": {}},
        ]

        result = queue.get_jobs()

        assert result["summary"]["pending"] == 2
        assert result["summary"]["processing"] == 1
        assert result["summary"]["completed"] == 1
        assert result["summary"]["failed"] == 2
        assert result["count"] == 6

    def test_stop_persists_state(self, write_queue_file):
        """stop() saves the queue to disk."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(_make_executor())

        # Manually add a pending job
        queue._jobs.append({
            "id": "persist-stop",
            "operation": "create_note",
            "params": {"title": "StopPersist"},
            "status": "pending",
            "queued_at": "2026-01-01T00:00:00",
            "started_at": None,
            "completed_at": None,
            "result": None,
            "error": None,
            "error_type": None,
        })

        queue.start()
        # Stop immediately before background thread picks it up
        queue.stop()

        # File should exist with the job
        with open(write_queue_file) as f:
            data = json.load(f)
        job_ids = [j["id"] for j in data["jobs"]]
        assert "persist-stop" in job_ids

    def test_immediate_execution_updates_last_api_call(self, write_queue_file):
        """Immediate execution updates _last_api_call timestamp."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue.set_executor(_make_executor({"success": True}))

        before = time.time()
        queue.submit("create_note", {"title": "Ts"})
        after = time.time()

        assert before <= queue._last_api_call <= after

    def test_load_handles_corrupt_file(self, write_queue_file):
        """_load() gracefully handles a corrupt JSON file."""
        with open(write_queue_file, "w") as f:
            f.write("{not valid json...")

        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._load()

        # Should reset to empty
        assert queue._jobs == []

    def test_load_handles_missing_file(self, write_queue_file):
        """_load() does nothing if file does not exist."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._load()

        assert queue._jobs == []

    def test_record_completed_strips_data_base64_from_params(
        self, write_queue_file
    ):
        """_record_completed strips data_base64 from persisted params."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)

        queue._record_completed(
            "add_attachment",
            {"note_guid": "n-1", "data_base64": "AAAA" * 1000, "filename": "f.png"},
            {"success": True},
        )

        # Check the recorded job params
        assert len(queue._jobs) == 1
        assert "data_base64" not in queue._jobs[0]["params"]
        assert queue._jobs[0]["params"]["filename"] == "f.png"

    def test_clear_completed_returns_zero_when_nothing_to_clear(
        self, write_queue_file
    ):
        """clear_completed returns 0 when there are only pending jobs."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._jobs = [
            {
                "id": "p1",
                "status": "pending",
                "operation": "x",
                "params": {},
                "queued_at": "2026-01-01T00:00:00",
                "started_at": None,
                "completed_at": None,
                "result": None,
                "error": None,
                "error_type": None,
            },
        ]

        removed = queue.clear_completed()

        assert removed == 0
        assert len(queue._jobs) == 1

    def test_get_jobs_paused_info(self, write_queue_file):
        """get_jobs reports paused state and remaining seconds."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._paused_until = time.time() + 60

        result = queue.get_jobs()

        assert result["paused"] is True
        assert result["pause_remaining_seconds"] > 0
        assert result["pause_remaining_seconds"] <= 60

    def test_get_jobs_not_paused(self, write_queue_file):
        """get_jobs reports not paused when paused_until is in the past."""
        queue = WriteQueue(write_queue_file, pace_seconds=0)
        queue._paused_until = 0

        result = queue.get_jobs()

        assert result["paused"] is False
        assert result["pause_remaining_seconds"] == 0
