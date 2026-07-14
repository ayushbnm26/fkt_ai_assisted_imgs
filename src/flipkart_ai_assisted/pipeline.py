"""Bounded, deadline-aware orchestration with durable per-FSN completion.

The decisive rule is intentionally visible here: a job reaches ``NO`` only
after an owned, complete gallery has been extracted and every distinct accepted
image has been fetched, decoded, and OCR-processed successfully.  Every raised
stage failure is committed as unresolved instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from .config import AppConfig
from .flipkart_client import FlipkartClient, verify_product_identity
from .gallery_extractor import FlipkartGalleryExtractor, canonical_gallery_url
from .image_fetcher import ImageFetcher
from .models import ErrorCode, FSNMetrics, JobStatus, PipelineError, Stage
from .ocr_detector import OCRDetectionResult, OCRDetector
from .reports import FSNRunReport, RunReport, SelectionRecord
from .state_store import JobRecord, StateStore, StateStoreError

if TYPE_CHECKING:
    from .browser_fallback import BrowserCapture


class BrowserFallbackLike(Protocol):
    def capture(self, fsn: str) -> Awaitable[BrowserCapture]: ...


_BROWSER_FALLBACK_CODES = {
    ErrorCode.GALLERY_NOT_FOUND,
    ErrorCode.GALLERY_AMBIGUOUS,
    ErrorCode.PARTIAL_GALLERY,
}
_PARTIAL_CODES = {
    ErrorCode.PARTIAL_GALLERY,
    ErrorCode.IMAGE_LIMIT_EXCEEDED,
    ErrorCode.FSN_DEADLINE_EXCEEDED,
}
_BLOCKED_CODES = {
    ErrorCode.ANTI_BOT_PAGE,
    ErrorCode.CAPTCHA_DETECTED,
    ErrorCode.PRODUCT_ID_MISMATCH,
    ErrorCode.GALLERY_AMBIGUOUS,
    ErrorCode.GALLERY_NOT_FOUND,
    ErrorCode.NO_PRODUCT_IMAGES,
}


def _add_timing(metrics: FSNMetrics, stage: Stage | str, elapsed: float) -> None:
    key = stage.value if isinstance(stage, Stage) else str(stage)
    metrics.stage_seconds[key] = metrics.stage_seconds.get(key, 0.0) + max(0.0, elapsed)


def _error_status(error: PipelineError) -> JobStatus:
    if error.code in _PARTIAL_CODES:
        return JobStatus.PARTIAL
    if error.code in _BLOCKED_CODES and not error.retryable:
        return JobStatus.BLOCKED
    return JobStatus.RETRYABLE_ERROR if error.retryable else JobStatus.TERMINAL_ERROR


def _jittered_backoff(config: AppConfig, fsn: str, attempt: int) -> float:
    base = config.base_retry_delay_seconds * (2 ** max(0, attempt - 1))
    digest = hashlib.sha256(f"{fsn}:{attempt}".encode()).digest()
    fraction = int.from_bytes(digest[:2], "big") / 65535
    return float(base + (base * 0.25 * fraction))


class Pipeline:
    """Run selected unique FSNs through independently bounded stages."""

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        page_client: FlipkartClient,
        image_fetcher: ImageFetcher,
        detector: OCRDetector,
        *,
        gallery_extractor: FlipkartGalleryExtractor | None = None,
        browser_fallback: BrowserFallbackLike | None = None,
        checkpoint_exporter: Callable[[], object] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.page_client = page_client
        self.image_fetcher = image_fetcher
        self.detector = detector
        self.gallery_extractor = gallery_extractor or FlipkartGalleryExtractor(config)
        self.browser_fallback = browser_fallback
        self.checkpoint_exporter = checkpoint_exporter
        self.logger = logger or logging.getLogger("flipkart_ai_assisted.pipeline")
        self._ocr_semaphore = asyncio.Semaphore(config.ocr_workers)
        self._export_lock = asyncio.Lock()

    async def run(
        self,
        fsns: Iterable[str],
        *,
        selection: Iterable[SelectionRecord] | None = None,
        command: str = "run",
        sample_seed: int | None = None,
        max_attempts: int | None = None,
    ) -> RunReport:
        ordered = tuple(dict.fromkeys(fsns))
        if len(ordered) > self.config.development_limit and not (
            self.config.full_run and self.config.confirm_full_run
        ):
            raise ValueError(
                f"Refusing {len(ordered)} FSNs without --full-run and --confirm-full-run"
            )
        attempts_limit = max_attempts or self.config.retry_count + 1
        started_wall = datetime.now(UTC)
        started = time.monotonic()
        run_id = uuid4().hex
        recovered = self.store.reclaim_stale_in_progress(
            self.config.fsn_deadline_seconds + self.config.cleanup_grace_seconds
        )

        reports: dict[str, FSNRunReport] = {}
        first_fatal: list[BaseException] = []
        queue: asyncio.Queue[str | None] = asyncio.Queue(
            maxsize=max(1, self.config.page_concurrency * 2)
        )

        async def worker() -> None:
            while True:
                fsn = await queue.get()
                try:
                    if fsn is None:
                        return
                    if first_fatal:
                        continue
                    reports[fsn] = await self._run_fsn_with_deadline(fsn, attempts_limit)
                    self._log_progress(ordered, reports, fsn, started)
                    await self._maybe_checkpoint_export(len(reports))
                except asyncio.CancelledError:
                    raise
                except StateStoreError as exc:
                    first_fatal.append(exc)
                except BaseException as exc:
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        raise
                    first_fatal.append(exc)
                finally:
                    queue.task_done()

        worker_count = max(1, min(self.config.page_concurrency, len(ordered) or 1))
        workers = [asyncio.create_task(worker()) for _ in range(worker_count)]
        try:
            for fsn in ordered:
                await queue.put(fsn)
            for _ in workers:
                await queue.put(None)
            await queue.join()
            await asyncio.gather(*workers)
        except asyncio.CancelledError:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise
        if first_fatal:
            raise first_fatal[0]

        selected = tuple(selection or (SelectionRecord(fsn, None) for fsn in ordered))
        ended_wall = datetime.now(UTC)
        return RunReport(
            run_id=run_id,
            command=command,
            started_at_utc=started_wall.isoformat(),
            ended_at_utc=ended_wall.isoformat(),
            elapsed_seconds=time.monotonic() - started,
            sample_seed=sample_seed,
            selection=selected,
            fsns=tuple(reports[fsn] for fsn in ordered),
            recovered_stale_fsns=recovered,
        )

    async def _run_fsn_with_deadline(self, fsn: str, max_attempts: int) -> FSNRunReport:
        started = time.monotonic()
        latest_metrics = FSNMetrics()
        attempt_history: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(self.config.fsn_deadline_seconds):
                while True:
                    claimed = self.store.claim_job(fsn, max_attempts=max_attempts)
                    if claimed is None:
                        existing = self.store.get_job(fsn)
                        if existing is None:
                            raise StateStoreError(f"Selected FSN has no checkpoint job: {fsn}")
                        return self._report_from_job(
                            existing,
                            time.monotonic() - started,
                            skipped_existing=existing.definitive,
                        )
                    try:
                        latest_metrics = FSNMetrics(attempt_history=list(attempt_history))
                        result_status, latest_metrics, evidence = await self._process_attempt(
                            fsn, claimed, latest_metrics
                        )
                    except PipelineError as error:
                        attempt_snapshot = latest_metrics.to_dict()
                        attempt_snapshot.pop("attempt_history", None)
                        attempt_history.append(attempt_snapshot)
                        status = _error_status(error)
                        latest_metrics.stage_seconds.setdefault(error.stage.value, 0.0)
                        failed = self.store.fail_job(
                            fsn,
                            status,
                            error.code,
                            str(error),
                            stage=error.stage.value,
                            retryable=error.retryable,
                            details={
                                "metrics": latest_metrics.to_dict(),
                                "http_status": error.http_status,
                                "url": error.url,
                                "image_index": error.image_index,
                                "retry_after_seconds": error.retry_after_seconds,
                            },
                        )
                        if error.retryable and failed.attempts < max_attempts:
                            delay = _jittered_backoff(self.config, fsn, failed.attempts)
                            if error.retry_after_seconds is not None:
                                delay = max(delay, error.retry_after_seconds)
                            await asyncio.sleep(delay)
                            continue
                        return self._report_from_job(
                            failed, time.monotonic() - started, metrics=latest_metrics
                        )
                    except asyncio.CancelledError:
                        self.store.fail_job(
                            fsn,
                            JobStatus.PARTIAL,
                            ErrorCode.UNEXPECTED_ERROR,
                            "FSN processing was interrupted",
                            stage=Stage.PIPELINE.value,
                            retryable=True,
                            details={"metrics": latest_metrics.to_dict()},
                        )
                        raise
                    except StateStoreError:
                        raise
                    except Exception as exc:
                        unexpected_error = PipelineError(
                            ErrorCode.UNEXPECTED_ERROR,
                            f"Unexpected {type(exc).__name__}: {exc}",
                            stage=Stage.PIPELINE,
                            retryable=True,
                        )
                        failed = self.store.fail_job(
                            fsn,
                            JobStatus.RETRYABLE_ERROR,
                            unexpected_error.code,
                            str(unexpected_error),
                            stage=unexpected_error.stage.value,
                            retryable=True,
                            details={"metrics": latest_metrics.to_dict()},
                        )
                        if failed.attempts < max_attempts:
                            await asyncio.sleep(
                                _jittered_backoff(self.config, fsn, failed.attempts)
                            )
                            continue
                        return self._report_from_job(
                            failed, time.monotonic() - started, metrics=latest_metrics
                        )
                    completed = self.store.complete_job(fsn, result_status, evidence=evidence)
                    return self._report_from_job(
                        completed, time.monotonic() - started, metrics=latest_metrics
                    )
        except TimeoutError:
            deadline_error = PipelineError(
                ErrorCode.FSN_DEADLINE_EXCEEDED,
                f"FSN exceeded the {self.config.fsn_deadline_seconds:.3g}s hard deadline",
                stage=Stage.PIPELINE,
                retryable=True,
            )
            current = self.store.get_job(fsn)
            if current is not None and not current.definitive:
                current = self.store.fail_job(
                    fsn,
                    JobStatus.PARTIAL,
                    deadline_error.code,
                    str(deadline_error),
                    stage=Stage.PIPELINE.value,
                    retryable=True,
                    details={"metrics": latest_metrics.to_dict()},
                )
            if current is None:
                raise StateStoreError(f"Deadline job disappeared from checkpoint: {fsn}") from None
            return self._report_from_job(
                current, time.monotonic() - started, metrics=latest_metrics
            )

    async def _process_attempt(
        self, fsn: str, claimed: JobRecord, metrics: FSNMetrics
    ) -> tuple[JobStatus, FSNMetrics, Mapping[str, Any]]:
        attempt_started = time.monotonic()

        stage_started = time.monotonic()
        try:
            snapshot = await self.page_client.fetch(fsn)
        finally:
            _add_timing(metrics, Stage.PAGE_FETCH, time.monotonic() - stage_started)

        stage_started = time.monotonic()
        capture: BrowserCapture | None = None
        try:
            verified = verify_product_identity(snapshot)
        except PipelineError as identity_error:
            if (
                identity_error.code is not ErrorCode.PRODUCT_IDENTITY_MISSING
                or self.browser_fallback is None
            ):
                raise
            browser_started = time.monotonic()
            capture = await self.browser_fallback.capture(fsn)
            metrics.browser_fallback = True
            _add_timing(metrics, Stage.BROWSER, time.monotonic() - browser_started)
            verified = verify_product_identity(capture.snapshot)
        finally:
            _add_timing(metrics, Stage.IDENTITY, time.monotonic() - stage_started)
        metrics.identity_verified = True
        metrics.active_fsn = verified.active_fsn
        metrics.identity_sources = [item.source for item in verified.evidence]

        stage_started = time.monotonic()
        try:
            gallery = self.gallery_extractor.extract(
                verified,
                network_json=() if capture is None else capture.network_json,
                rendered_html=None if capture is None else capture.rendered_html,
            )
        except PipelineError as extraction_error:
            if (
                extraction_error.code not in _BROWSER_FALLBACK_CODES
                or self.browser_fallback is None
                or capture is not None
            ):
                raise
            browser_started = time.monotonic()
            capture = await self.browser_fallback.capture(fsn)
            metrics.browser_fallback = True
            _add_timing(metrics, Stage.BROWSER, time.monotonic() - browser_started)
            browser_verified = verify_product_identity(capture.snapshot)
            verified = browser_verified
            gallery = self.gallery_extractor.extract(
                browser_verified,
                network_json=capture.network_json,
                rendered_html=capture.rendered_html,
            )
        finally:
            _add_timing(metrics, Stage.GALLERY, time.monotonic() - stage_started)
        metrics.gallery_complete = gallery.complete
        metrics.gallery_ownership = gallery.ownership_evidence
        if not gallery.complete:
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Gallery extractor returned an incomplete image set",
                stage=Stage.GALLERY,
                retryable=True,
            )
        if not gallery.accepted:
            raise PipelineError(
                ErrorCode.NO_PRODUCT_IMAGES,
                "Authoritative gallery contains no accepted product images",
                stage=Stage.GALLERY,
                retryable=False,
            )

        metrics.extraction_strategy = gallery.strategy.value
        metrics.images_discovered = len(gallery.accepted) + len(gallery.rejected)
        metrics.images_accepted = len(gallery.accepted)
        metrics.images_rejected = len(gallery.rejected)
        for rejected in gallery.rejected:
            reason = rejected.rejection_reason or "rejected"
            metrics.rejection_counts[reason] = metrics.rejection_counts.get(reason, 0) + 1
            self.store.save_image_state(
                fsn,
                rejected.gallery_index,
                "REJECTED",
                evidence={
                    "media_type": rejected.media_type.value,
                    "reason": reason,
                    "source_path": rejected.source_path,
                },
            )

        seen_bytes: dict[str, bool] = {}
        positive_evidence: Mapping[str, Any] | None = None
        for media in gallery.accepted:
            self.store.heartbeat(fsn)
            fetch_started = time.monotonic()
            downloaded = await self.image_fetcher.fetch(media)
            _add_timing(metrics, Stage.IMAGE_DOWNLOAD, downloaded.elapsed_seconds)
            _add_timing(metrics, Stage.IMAGE_DECODE, downloaded.decode_elapsed_seconds)
            metrics.images_downloaded += 1
            url_hash = hashlib.sha256(media.normalized_url.encode()).hexdigest()

            if downloaded.sha256 in seen_bytes:
                duplicate_detected = seen_bytes[downloaded.sha256]
                self.store.save_image_state(
                    fsn,
                    media.gallery_index,
                    "DUPLICATE_BYTES",
                    normalized_url_hash=url_hash,
                    image_sha256=downloaded.sha256,
                    ocr_fingerprint=self.detector.fingerprint,
                    ocr_detected=duplicate_detected,
                    elapsed_ms=(time.monotonic() - fetch_started) * 1000,
                    evidence={"reused_identical_bytes": True},
                )
                if duplicate_detected:
                    metrics.early_stop = True
                    positive_evidence = {"reused_identical_bytes": downloaded.sha256}
                    break
                continue

            cached = self.store.get_ocr_cache(downloaded.sha256, self.detector.fingerprint)
            if cached is not None:
                metrics.cache_hits += 1
                seen_bytes[downloaded.sha256] = cached.detected
                self.store.save_image_state(
                    fsn,
                    media.gallery_index,
                    "OCR_CACHE_HIT",
                    normalized_url_hash=url_hash,
                    image_sha256=downloaded.sha256,
                    ocr_fingerprint=self.detector.fingerprint,
                    ocr_detected=cached.detected,
                    elapsed_ms=(time.monotonic() - fetch_started) * 1000,
                    evidence=cached.evidence,
                )
                if cached.detected:
                    metrics.early_stop = True
                    positive_evidence = dict(cached.evidence)
                    break
                continue

            ocr_started = time.monotonic()
            result = await self._run_ocr(downloaded.content, media.gallery_index)
            metrics.images_ocr_processed += 1
            _add_timing(metrics, Stage.OCR, time.monotonic() - ocr_started)

            if result.borderline_rechecked and not result.detected and media.original_url:
                high_url = canonical_gallery_url(media.original_url, self.config.high_image_size)
                high_media = replace(media, normalized_url=high_url)
                high_downloaded = await self.image_fetcher.fetch(high_media)
                metrics.images_downloaded += 1
                _add_timing(metrics, Stage.IMAGE_DOWNLOAD, high_downloaded.elapsed_seconds)
                _add_timing(metrics, Stage.IMAGE_DECODE, high_downloaded.decode_elapsed_seconds)
                ocr_started = time.monotonic()
                result = await self._run_ocr(
                    downloaded.content,
                    media.gallery_index,
                    high_resolution=high_downloaded.content,
                )
                metrics.images_ocr_processed += 1
                _add_timing(metrics, Stage.OCR, time.monotonic() - ocr_started)

            evidence = result.to_dict(include_attempts=True)
            seen_bytes[downloaded.sha256] = result.detected
            # A borderline decision that depended on separately fetched bytes is
            # not cached under the moderate hash alone.
            if not result.borderline_rechecked:
                self.store.put_ocr_cache(
                    downloaded.sha256,
                    self.detector.fingerprint,
                    result.detected,
                    evidence,
                    elapsed_ms=result.elapsed_seconds * 1000,
                )
            self.store.save_image_state(
                fsn,
                media.gallery_index,
                "OCR_POSITIVE" if result.detected else "OCR_NEGATIVE",
                normalized_url_hash=url_hash,
                image_sha256=downloaded.sha256,
                ocr_fingerprint=self.detector.fingerprint,
                ocr_detected=result.detected,
                elapsed_ms=(time.monotonic() - fetch_started) * 1000,
                evidence=evidence,
            )
            if result.detected:
                metrics.early_stop = True
                positive_evidence = evidence
                break

        _add_timing(metrics, "attempt_total", time.monotonic() - attempt_started)
        identity = [asdict(item) for item in verified.evidence]
        base_evidence: dict[str, Any] = {
            "attempt": claimed.attempts,
            "active_fsn": verified.active_fsn,
            "identity_evidence": identity,
            "gallery_ownership": gallery.ownership_evidence,
            "gallery_strategy": gallery.strategy.value,
            "metrics": metrics.to_dict(),
        }
        if positive_evidence is not None:
            base_evidence["ocr_evidence"] = positive_evidence
            return JobStatus.YES, metrics, base_evidence
        # Reaching this line proves that every distinct accepted image either
        # completed OCR or reused a completed byte-identical negative decision.
        return JobStatus.NO, metrics, base_evidence

    async def _run_ocr(
        self, content: bytes, image_index: int, *, high_resolution: bytes | None = None
    ) -> OCRDetectionResult:
        async with self._ocr_semaphore:
            return await asyncio.to_thread(
                self.detector.detect,
                content,
                image_index=image_index,
                high_resolution_image=high_resolution,
            )

    @staticmethod
    def _report_from_job(
        job: JobRecord,
        elapsed: float,
        *,
        metrics: FSNMetrics | None = None,
        skipped_existing: bool = False,
    ) -> FSNRunReport:
        stored_metrics = job.evidence.get("metrics", {})
        if metrics is not None:
            metric_values = metrics.to_dict()
        elif isinstance(stored_metrics, dict):
            metric_values = dict(stored_metrics)
        else:
            metric_values = {}
        return FSNRunReport(
            fsn=job.fsn,
            status=job.status.value,
            definitive=job.definitive,
            attempts=job.attempts,
            elapsed_seconds=elapsed,
            metrics=metric_values,
            error_code=job.error_code,
            error_message=job.error_message,
            skipped_existing=skipped_existing,
        )

    def _log_progress(
        self,
        ordered: tuple[str, ...],
        reports: Mapping[str, FSNRunReport],
        current_fsn: str,
        started: float,
    ) -> None:
        elapsed = time.monotonic() - started
        completed = len(reports)
        yes = sum(item.status == JobStatus.YES.value for item in reports.values())
        no = sum(item.status == JobStatus.NO.value for item in reports.values())
        unresolved = completed - yes - no
        average = elapsed / completed if completed else 0.0
        eta = average * (len(ordered) - completed)
        self.logger.info(
            "progress %d/%d fsn=%s yes=%d no=%d unresolved=%d avg=%.2fs eta=%.1fs",
            completed,
            len(ordered),
            current_fsn,
            yes,
            no,
            unresolved,
            average,
            eta,
            extra={
                "event": "progress",
                "completed": completed,
                "requested": len(ordered),
                "current_fsn": current_fsn,
                "yes": yes,
                "no": no,
                "unresolved": unresolved,
                "average_seconds": average,
                "eta_seconds": eta,
            },
        )

    async def _maybe_checkpoint_export(self, completed_count: int) -> None:
        if (
            self.checkpoint_exporter is None
            or completed_count <= 0
            or completed_count % self.config.export_interval
        ):
            return
        async with self._export_lock:
            export_started = time.monotonic()
            try:
                await asyncio.to_thread(self.checkpoint_exporter)
            except Exception as exc:
                # SQLite is canonical. A locked Excel destination is observable
                # but must never roll back or relabel committed FSN state.
                self.logger.error(
                    "checkpoint Excel export failed: %s",
                    exc,
                    extra={"event": "checkpoint_export_failed", "error": str(exc)},
                )
            else:
                self.logger.info(
                    "checkpoint Excel export completed in %.3fs",
                    time.monotonic() - export_started,
                    extra={"event": "checkpoint_export_completed"},
                )
