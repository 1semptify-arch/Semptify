"""
Job Processor - Background Task Processing System
============================================

Handles asynchronous background jobs for document analysis and processing.
"""

import asyncio
import atexit
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from app.core.id_gen import make_id
from app.core.log_redaction import safe_exception_log_details
from app.core.utc import utc_now

logger = logging.getLogger(__name__)

try:
    from sqlalchemy import select

    from app.core.database import get_db_session
    from app.models.models import DeepOCRStatus, DocumentPipelineIndex

    HAS_DB_INDEX = True
except Exception:
    HAS_DB_INDEX = False
    DocumentPipelineIndex = None  # type: ignore
    DeepOCRStatus = None  # type: ignore


def sanitize_deep_ocr_payload(
    payload: dict[str, Any] | None, *, vault_id: str | None = None
) -> dict[str, str]:
    """Return the only operational metadata Deep OCR may persist server-side.

    ``DocumentPipelineIndex`` is a status queue for this legacy path, not a
    document or analysis store. The vault link is needed so Document Center can
    find the status row for the vault document. Everything else — filenames,
    extracted text, analysis results, overlay ids, errors, and redundant
    timestamps — is either tenant content or derivable state and must not be
    written to PostgreSQL. Analysis output belongs in the tenant-owned overlay;
    job-status memory carries only non-content identifiers and counts.
    """
    existing = payload if isinstance(payload, dict) else {}
    resolved_vault_id = vault_id or existing.get("vault_id")
    if isinstance(resolved_vault_id, str) and resolved_vault_id:
        return {"vault_id": resolved_vault_id}
    return {}


class JobStatus(Enum):
    """Job status types."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    RETRYING = "retrying"


class JobPriority(Enum):
    """Job priority levels."""

    LOW = 1
    NORMAL = 2
    HIGH = 3
    URGENT = 4


@dataclass
class Job:
    """Background job definition."""

    id: str
    type: str
    payload: dict[str, Any]
    status: JobStatus = JobStatus.PENDING
    priority: JobPriority = JobPriority.NORMAL
    created_at: datetime = field(default_factory=lambda: utc_now())
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error_message: str | None = None
    result: dict[str, Any] | None = None
    retry_count: int = 0
    max_retries: int = 3
    timeout_seconds: int = 300
    progress: float = 0.0
    user_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return {
            "id": self.id,
            "type": self.type,
            "status": self.status.value,
            "priority": self.priority.value,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "error_message": self.error_message,
            "result": self.result,
            "retry_count": self.retry_count,
            "max_retries": self.max_retries,
            "timeout_seconds": self.timeout_seconds,
            "progress": self.progress,
            "user_id": self.user_id,
        }


class JobQueue:
    """Priority-based job queue."""

    def __init__(self, max_size: int = 10000):
        self.max_size = max_size
        self._queues: dict[JobPriority, deque] = {priority: deque() for priority in JobPriority}
        self._lock = threading.Lock()
        self._not_empty = threading.Condition(self._lock)

    def put(self, job: Job):
        """Add job to queue."""
        with self._lock:
            if len(self) >= self.max_size:
                # Remove oldest low priority job if needed
                self._remove_oldest_low_priority()

            self._queues[job.priority].append(job)
            self._not_empty.notify()

    def get(self, timeout: float | None = None) -> Job | None:
        """Get next job from queue."""
        with self._lock:
            # Wait for job to be available
            while self.is_empty():
                if not self._not_empty.wait(timeout):
                    return None

            # Get highest priority job
            for priority in sorted(JobPriority, key=lambda p: p.value, reverse=True):
                if self._queues[priority]:
                    return self._queues[priority].popleft()

            return None

    def is_empty(self) -> bool:
        """Check if queue is empty."""
        return all(len(queue) == 0 for queue in self._queues.values())

    def __len__(self) -> int:
        """Get total queue size."""
        return sum(len(queue) for queue in self._queues.values())

    def _remove_oldest_low_priority(self):
        """Remove oldest low priority job."""
        if self._queues[JobPriority.LOW]:
            self._queues[JobPriority.LOW].popleft()


class JobProcessor:
    """Background job processor."""

    def __init__(self, max_workers: int = 4):
        self.max_workers = max_workers
        self.job_queue = JobQueue()
        self.running_jobs: dict[str, Job] = {}
        self.completed_jobs: dict[str, Job] = {}
        self.job_handlers: dict[str, Callable] = {}

        # Worker threads
        self.workers: list[threading.Thread] = []
        self.shutdown_event = threading.Event()

        # Statistics
        self.stats = {
            "jobs_processed": 0,
            "jobs_failed": 0,
            "jobs_cancelled": 0,
            "total_processing_time": 0.0,
            "average_processing_time": 0.0,
        }

        # Job retention
        self.max_completed_jobs = 1000

    def register_handler(self, job_type: str, handler: Callable):
        """Register a job handler."""
        self.job_handlers[job_type] = handler
        logger.info(f"Registered job handler for type: {job_type}")

    def submit_job(
        self,
        job_type: str,
        payload: dict[str, Any],
        priority: JobPriority = JobPriority.NORMAL,
        user_id: str = None,
        **kwargs,
    ) -> str:
        """Submit a new job."""
        job_id = make_id("job")

        job = Job(id=job_id, type=job_type, payload=payload, priority=priority, user_id=user_id, **kwargs)

        self.job_queue.put(job)
        logger.info(f"Submitted job {job_id} of type {job_type}")

        return job_id

    def start(self):
        """Start the job processor."""
        if self.workers:
            return  # Already started

        # Start worker threads
        for i in range(self.max_workers):
            worker = threading.Thread(target=self._worker_loop, name=f"JobWorker-{i}")
            worker.daemon = True
            worker.start()
            self.workers.append(worker)

        logger.info(f"Started job processor with {self.max_workers} workers")

    def stop(self):
        """Stop the job processor."""
        self.shutdown_event.set()

        # Wait for workers to finish
        for worker in self.workers:
            worker.join(timeout=5)

        self.workers.clear()
        logger.info("Stopped job processor")

    def _worker_loop(self):
        """Worker thread main loop."""
        while not self.shutdown_event.is_set():
            try:
                # Get next job
                job = self.job_queue.get(timeout=1.0)
                if job is None:
                    continue

                # Process job
                self._process_job(job)

            except Exception as e:
                logger.error(f"Worker error: {e}")

    def _process_job(self, job: Job):
        """Process a single job."""
        job.status = JobStatus.RUNNING
        job.started_at = utc_now()
        self.running_jobs[job.id] = job

        start_time = time.time()

        # Send job started notification
        self._send_job_notification(job, "started")

        try:
            # Check if handler exists
            if job.type not in self.job_handlers:
                raise ValueError(f"No handler registered for job type: {job.type}")

            handler = self.job_handlers[job.type]

            # Execute job with timeout
            result = asyncio.run(self._execute_with_timeout(handler, job.payload, job.timeout_seconds))

            # Mark as completed
            job.status = JobStatus.COMPLETED
            job.result = result
            job.progress = 100.0
            job.completed_at = utc_now()

            self.stats["jobs_processed"] += 1

            # Send job completed notification
            self._send_job_notification(job, "completed")

            logger.info(f"Completed job {job.id}")

        except Exception as e:
            job.error_message = str(e)
            job.completed_at = utc_now()

            # Check if should retry
            if job.retry_count < job.max_retries:
                job.status = JobStatus.RETRYING
                job.retry_count += 1

                # Send job retry notification
                self._send_job_notification(job, "retrying")

                # Re-queue with delay
                def retry_job():
                    time.sleep(min(60, job.retry_count * 10))  # Exponential backoff
                    job.status = JobStatus.PENDING
                    job.started_at = None
                    job.completed_at = None
                    self.job_queue.put(job)

                retry_thread = threading.Thread(target=retry_job)
                retry_thread.daemon = True
                retry_thread.start()

                logger.warning(f"Retrying job {job.id} (attempt {job.retry_count})")
            else:
                job.status = JobStatus.FAILED
                self.stats["jobs_failed"] += 1

                # Send job failed notification
                self._send_job_notification(job, "failed")

                logger.error(f"Failed job {job.id}: {e}")

        finally:
            # Update statistics
            processing_time = time.time() - start_time
            self.stats["total_processing_time"] += processing_time
            self.stats["average_processing_time"] = (
                self.stats["total_processing_time"] / self.stats["jobs_processed"]
                if self.stats["jobs_processed"] > 0
                else 0
            )

            # Move to completed jobs
            if job.id in self.running_jobs:
                del self.running_jobs[job.id]

            self.completed_jobs[job.id] = job

            # Clean up old completed jobs
            self._cleanup_completed_jobs()

    def _send_job_notification(self, job: Job, status: str):
        """Send real-time job status notification via WebSocket."""
        try:
            from app.core.websocket_manager import WebSocketMessage, get_websocket_manager

            ws_manager = get_websocket_manager()

            # The owner-directed message keeps the result; the cross-user
            # monitoring broadcast is metadata-only because job results and error
            # strings can carry tenant document text.
            monitoring_data = {
                "job_id": job.id,
                "type": job.type,
                "status": status,
                "progress": job.progress,
                "retry_count": job.retry_count,
                "max_retries": job.max_retries,
                "created_at": job.created_at.isoformat(),
                "started_at": job.started_at.isoformat() if job.started_at else None,
                "completed_at": job.completed_at.isoformat() if job.completed_at else None,
                "has_result": job.result is not None,
                "has_error": bool(job.error_message),
            }

            # Send to user if user_id is available
            if job.user_id:
                asyncio.run(
                    ws_manager.send_job_status_update(
                        user_id=job.user_id, job_id=job.id, status=status, progress=job.progress, result=job.result
                    )
                )

            # Also broadcast to job monitoring subscription
            asyncio.run(
                ws_manager.broadcast_to_subscription(
                    "job_monitoring", WebSocketMessage(type="job_update", data=monitoring_data, timestamp=utc_now())
                )
            )

        except Exception as e:
            logger.error(f"Failed to send job notification: {e}")

    async def _execute_with_timeout(self, handler: Callable, payload: dict[str, Any], timeout_seconds: int) -> Any:
        """Execute handler with timeout."""
        try:
            if asyncio.iscoroutinefunction(handler):
                return await asyncio.wait_for(handler(payload), timeout=timeout_seconds)
            else:
                # Run synchronous function in thread pool
                loop = asyncio.get_event_loop()
                return await loop.run_in_executor(None, handler, payload)
        except TimeoutError:
            raise TimeoutError(f"Job timed out after {timeout_seconds} seconds")

    def _cleanup_completed_jobs(self):
        """Clean up old completed jobs."""
        if len(self.completed_jobs) > self.max_completed_jobs:
            # Remove oldest jobs
            sorted_jobs = sorted(self.completed_jobs.items(), key=lambda x: x[1].completed_at or x[1].created_at)

            jobs_to_remove = len(self.completed_jobs) - self.max_completed_jobs
            for job_id, _ in sorted_jobs[:jobs_to_remove]:
                del self.completed_jobs[job_id]

    def get_job_status(self, job_id: str) -> dict[str, Any] | None:
        """Get job status."""
        # Check running jobs
        if job_id in self.running_jobs:
            return self.running_jobs[job_id].to_dict()

        # Check completed jobs
        if job_id in self.completed_jobs:
            return self.completed_jobs[job_id].to_dict()

        # Check queue
        for queue in self.job_queue._queues.values():
            for job in queue:
                if job.id == job_id:
                    return job.to_dict()

        return None

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a job."""
        # Remove from queue if pending
        for queue in self.job_queue._queues.values():
            for i, job in enumerate(queue):
                if job.id == job_id and job.status == JobStatus.PENDING:
                    job.status = JobStatus.CANCELLED
                    del queue[i]
                    self.completed_jobs[job_id] = job
                    self.stats["jobs_cancelled"] += 1
                    return True

        # Cannot cancel running jobs (would need interrupt mechanism)
        return False

    def get_user_jobs(self, user_id: str, status: JobStatus | None = None) -> list[dict[str, Any]]:
        """Get jobs for a specific user."""
        user_jobs = []

        # Check running jobs
        for job in self.running_jobs.values():
            if job.user_id == user_id and (status is None or job.status == status):
                user_jobs.append(job.to_dict())

        # Check completed jobs
        for job in self.completed_jobs.values():
            if job.user_id == user_id and (status is None or job.status == status):
                user_jobs.append(job.to_dict())

        return sorted(user_jobs, key=lambda x: x["created_at"], reverse=True)

    def get_queue_stats(self) -> dict[str, Any]:
        """Get queue statistics."""
        queue_sizes = {priority.name.lower(): len(queue) for priority, queue in self.job_queue._queues.items()}

        return {
            "total_pending": sum(queue_sizes.values()),
            "by_priority": queue_sizes,
            "running": len(self.running_jobs),
            "completed": len(self.completed_jobs),
            "workers": len(self.workers),
            "stats": self.stats.copy(),
        }

    def update_job_progress(self, job_id: str, progress: float, message: str = None):
        """Update job progress."""
        if job_id in self.running_jobs:
            job = self.running_jobs[job_id]
            job.progress = min(100.0, max(0.0, progress))

            if message:
                job.result = job.result or {}
                job.result["progress_message"] = message


# Global job processor instance
_job_processor: JobProcessor | None = None


def get_job_processor() -> JobProcessor:
    """Get the global job processor instance."""
    global _job_processor

    if _job_processor is None:
        _job_processor = JobProcessor(max_workers=4)
        _job_processor.start()

        # Register default handlers
        register_default_handlers(_job_processor)

    return _job_processor


def register_default_handlers(processor: JobProcessor):
    """Register default job handlers."""

    async def document_analysis_handler(payload: dict[str, Any]) -> dict[str, Any]:
        """Handle document analysis job."""
        document_id = payload.get("document_id")
        analysis_type = payload.get("analysis_type", "basic")

        logger.info(f"Starting document analysis for {document_id}")

        # Simulate analysis work
        await asyncio.sleep(2)

        # Update progress
        processor.update_job_progress(payload.get("job_id"), 25, "Extracting text...")
        await asyncio.sleep(1)

        processor.update_job_progress(payload.get("job_id"), 50, "Analyzing content...")
        await asyncio.sleep(1)

        processor.update_job_progress(payload.get("job_id"), 75, "Generating insights...")
        await asyncio.sleep(1)

        processor.update_job_progress(payload.get("job_id"), 100, "Analysis complete")

        return {
            "document_id": document_id,
            "analysis_type": analysis_type,
            "results": {"pages": 10, "word_count": 5000, "language": "en", "confidence": 0.95},
        }

    async def thumbnail_generation_handler(payload: dict[str, Any]) -> dict[str, Any]:
        """Handle thumbnail generation job."""
        document_id = payload.get("document_id")
        page_numbers = payload.get("page_numbers", [1])

        logger.info(f"Generating thumbnails for {document_id}")

        # Simulate thumbnail generation
        await asyncio.sleep(1)

        return {
            "document_id": document_id,
            "thumbnails": [
                {"page": page, "url": f"/thumbnails/{document_id}/page_{page}.jpg", "size": "200x300"}
                for page in page_numbers
            ],
        }

    async def document_indexing_handler(payload: dict[str, Any]) -> dict[str, Any]:
        """Handle document indexing job."""
        document_id = payload.get("document_id")
        content = payload.get("content", "")

        logger.info(f"Indexing document {document_id}")

        # Simulate indexing
        await asyncio.sleep(0.5)

        return {
            "document_id": document_id,
            "indexed_words": len(content.split()),
            "keywords": ["housing", "tenant", "rights"][:10],
            "indexed_at": utc_now().isoformat(),
        }

    async def deep_ocr_handler(payload: dict[str, Any]) -> dict[str, Any]:
        """Handle Deep OCR pass-2 job.

        Picks up documents in `pending` status and flips `deep_ocr_status` to
        `processing`, runs the Semantic Context Engine on the raw OCR text produced
        by Pass 1, then marks `deep_ocr_status` `complete` or `failed`. The returned
        job result contains only non-content status metadata; extracted content
        belongs solely in the tenant-owned overlay.
        """
        doc_id = payload.get("doc_id")
        user_id = payload.get("user_id")
        vault_id = payload.get("vault_id")

        if not doc_id or not user_id:
            raise ValueError("deep_ocr payload must include doc_id and user_id")

        if not HAS_DB_INDEX:
            return {"status": "skipped", "reason": "db_index_unavailable"}

        # Upsert pipeline index row and mark as processing.
        async with get_db_session() as db:
            result = await db.execute(
                select(DocumentPipelineIndex).where(DocumentPipelineIndex.doc_id == doc_id)  # type: ignore[arg-type]
            )
            row = result.scalar_one_or_none()
            if row is None:
                row = DocumentPipelineIndex(
                    doc_id=doc_id,
                    user_id=user_id,
                    payload_json=json.dumps(sanitize_deep_ocr_payload({}, vault_id=vault_id)),
                    deep_ocr_status=DeepOCRStatus.PENDING.value,  # type: ignore[union-attr]
                )
                db.add(row)
                await db.commit()
            else:
                try:
                    existing_payload = json.loads(row.payload_json or "{}")
                except (json.JSONDecodeError, TypeError):
                    existing_payload = {}
                row.payload_json = json.dumps(sanitize_deep_ocr_payload(existing_payload, vault_id=vault_id))
            row.deep_ocr_status = DeepOCRStatus.PROCESSING.value  # type: ignore[union-attr]
            row.updated_at = utc_now()
            await db.commit()

        logger.info(f"Deep OCR processing started for doc {doc_id}")

        # Run the Semantic Context Engine on Pass 1 raw OCR text.
        pass2_status = DeepOCRStatus.COMPLETE.value  # type: ignore[union-attr]
        pass2_results: list[dict[str, Any]] = []
        pass2_error_code: str | None = None
        overlay_id: str | None = None

        try:
            from app.services.document_intake import get_intake_engine
            from app.services.semantic_context_engine import SemanticContextEngine

            engine = get_intake_engine()
            doc = engine.get_document(doc_id)
            if doc is None:
                raise ValueError(f"IntakeDocument {doc_id} not found")

            raw_text = None
            if doc.extraction and doc.extraction.full_text:
                raw_text = doc.extraction.full_text

            if not raw_text:
                # Pass 1 has not produced text; cannot run Pass 2.
                pass2_status = DeepOCRStatus.NEEDS_REPROCESS.value  # type: ignore[union-attr]
                pass2_error_code = "pass1_text_unavailable"
            else:
                # Pass 1 extraction is the source of truth for document type.
                doc_type = (
                    doc.extraction.doc_type.value
                    if doc.extraction and doc.extraction.doc_type
                    else None
                )
                # Run CPU-bound regex work off the event loop thread.
                results = await asyncio.to_thread(SemanticContextEngine().extract, raw_text, doc_type)
                pass2_results = [r.to_dict() for r in results]

                # Write structured Pass 2 results to the user's cloud overlays so the
                # Document Center can read real data instead of processing_incomplete.
                try:
                    from app.core.auto_refresh import ensure_valid_token
                    from app.core.overlay_types import OverlayType
                    from app.core.user_id import get_provider_from_user_id
                    from app.models.unified_overlay_models import CreateOverlayRequest
                    from app.services.storage import get_provider
                    from app.services.unified_overlay_manager import UnifiedOverlayManager

                    provider_code = get_provider_from_user_id(user_id) or getattr(doc, "storage_provider", None)
                    if not provider_code or provider_code == "local":
                        logger.info(
                            "Skipping overlay write for doc %s (provider=%s)",
                            doc_id,
                            provider_code or "unknown",
                        )
                    else:
                        async with get_db_session() as db:
                            is_valid, token, _ = await ensure_valid_token(user_id, db)
                            if not is_valid or not token:
                                raise RuntimeError("No valid access token for overlay creation")
                            access_token = token.access_token

                        storage = get_provider(provider_code, access_token=access_token)
                        manager = UnifiedOverlayManager(storage, user_id)

                        # Document Center queries overlays by safe_filename (vault_id.ext).
                        if vault_id and doc.filename:
                            ext = doc.filename.rsplit(".", 1)[-1].lower() if "." in doc.filename else "bin"
                            safe_filename = f"{vault_id}.{ext}"
                        else:
                            safe_filename = doc.id

                        vault_path = getattr(doc, "storage_path", None) or vault_id or ""

                        formatted_dates = [
                            f"{r.get('raw_text', '')} — {r.get('semantic_label', 'date')}"
                            + (f" ({r.get('trigger_phrase', '')})" if r.get("trigger_phrase") else "")
                            for r in pass2_results
                        ]

                        payload = {
                            "text": raw_text,
                            "dates": formatted_dates,
                            "semantic_dates": pass2_results,
                            "parties": [],
                            "amounts": [],
                            "key_terms": [],
                            "source": "deep_ocr_pass2",
                        }

                        overlay_resp = await manager.create_overlay(
                            CreateOverlayRequest(
                                overlay_type=OverlayType.DOCUMENT_EXTRACTION,
                                document_id=safe_filename,
                                vault_path=vault_path,
                                payload=payload,
                                metadata={
                                    "doc_id": doc_id,
                                    "vault_id": vault_id,
                                    "processed_at": utc_now().isoformat(),
                                    "engine": "SemanticContextEngine",
                                },
                                ephemeral=False,
                            )
                        )
                        if overlay_resp.success:
                            overlay_id = overlay_resp.overlay_id
                            logger.info(
                                "Deep OCR overlay created for doc %s: %s",
                                doc_id,
                                overlay_id,
                            )
                        else:
                            raise RuntimeError(f"Overlay creation failed: {overlay_resp.message}")
                except Exception as exc:
                    logger.error(
                        "Deep OCR overlay creation failed for doc %s: %s",
                        doc_id,
                        safe_exception_log_details(exc),
                    )
                    pass2_status = DeepOCRStatus.FAILED.value  # type: ignore[union-attr]
                    pass2_error_code = "overlay_write_failed"

        except Exception as exc:
            logger.error(
                "Deep OCR Pass 2 failed for doc %s: %s",
                doc_id,
                safe_exception_log_details(exc),
            )
            pass2_status = DeepOCRStatus.FAILED.value  # type: ignore[union-attr]
            pass2_error_code = "deep_ocr_failed"

        # Persist only the final status. Pass 2 analysis is durable in the
        # tenant-owned overlay when overlay creation succeeds. The job result
        # below intentionally carries no analysis or raw exception detail.
        async with get_db_session() as db:
            result = await db.execute(
                select(DocumentPipelineIndex).where(DocumentPipelineIndex.doc_id == doc_id)  # type: ignore[arg-type]
            )
            row = result.scalar_one_or_none()
            if row is not None:
                try:
                    existing_payload = json.loads(row.payload_json or "{}")
                except (json.JSONDecodeError, TypeError):
                    existing_payload = {}
                row.payload_json = json.dumps(sanitize_deep_ocr_payload(existing_payload, vault_id=vault_id))
                row.deep_ocr_status = pass2_status
                row.updated_at = utc_now()
                await db.commit()

        return {
            "doc_id": doc_id,
            "vault_id": vault_id,
            "status": pass2_status,
            "pass2_result_count": len(pass2_results),
            "overlay_id": overlay_id,
            "error": pass2_error_code,
        }

    # Register handlers
    processor.register_handler("document_analysis", document_analysis_handler)
    processor.register_handler("thumbnail_generation", thumbnail_generation_handler)
    processor.register_handler("document_indexing", document_indexing_handler)
    processor.register_handler("deep_ocr", deep_ocr_handler)


# Helper functions
def submit_document_analysis_job(document_id: str, analysis_type: str = "basic", user_id: str = None) -> str:
    """Submit document analysis job."""
    processor = get_job_processor()
    return processor.submit_job(
        job_type="document_analysis",
        payload={
            "document_id": document_id,
            "analysis_type": analysis_type,
            "job_id": make_id("job"),  # Will be overridden
        },
        priority=JobPriority.NORMAL,
        user_id=user_id,
    )


def submit_deep_ocr_job(
    doc_id: str,
    user_id: str,
    vault_id: str | None = None,
    priority: JobPriority = JobPriority.NORMAL,
    payload: dict[str, Any] | None = None,
) -> str:
    """Submit a Deep OCR pass-2 job for the given intake document."""
    processor = get_job_processor()
    payload = payload or {}
    payload.update({"doc_id": doc_id, "user_id": user_id, "vault_id": vault_id})
    return processor.submit_job(
        job_type="deep_ocr",
        payload=payload,
        priority=priority,
        user_id=user_id,
    )


def submit_thumbnail_generation_job(document_id: str, page_numbers: list[int] = None, user_id: str = None) -> str:
    """Submit thumbnail generation job."""
    processor = get_job_processor()
    return processor.submit_job(
        job_type="thumbnail_generation",
        payload={"document_id": document_id, "page_numbers": page_numbers or [1]},
        priority=JobPriority.LOW,
        user_id=user_id,
    )


def get_job_status(job_id: str) -> dict[str, Any] | None:
    """Get job status."""
    processor = get_job_processor()
    return processor.get_job_status(job_id)


def get_user_jobs(user_id: str, status: str | None = None) -> list[dict[str, Any]]:
    """Get user's jobs."""
    processor = get_job_processor()
    job_status = JobStatus(status) if status else None
    return processor.get_user_jobs(user_id, job_status)


def get_job_queue_stats() -> dict[str, Any]:
    """Get job queue statistics."""
    processor = get_job_processor()
    return processor.get_queue_stats()


# Cleanup on shutdown


def _shutdown_job_processor():
    global _job_processor
    if _job_processor is not None:
        _job_processor.stop()


atexit.register(_shutdown_job_processor)
