"""Bounded, deadline-aware orchestration with durable per-FSN completion.

The decisive rule is intentionally visible here: a job reaches ``NO`` only
after an owned, complete gallery has been extracted and every distinct accepted
image has been fetched, decoded, and OCR-processed successfully.  Every raised
stage failure is committed as unresolved instead.
"""

from __future__ import annotations

import asyncio
import copy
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
from .models import (
    DownloadedImage,
    ErrorCode,
    ExtractionStrategy,
    FSNMetrics,
    GalleryExtraction,
    JobStatus,
    MediaType,
    PageSnapshot,
    PipelineError,
    Stage,
)
from .ocr_detector import OCRDetectionResult, OCRDetector
from .reports import FSNRunReport, RunReport, SelectionRecord
from .state_store import JobRecord, StateStore, StateStoreError

if TYPE_CHECKING:
    from .browser_fallback import BrowserCapture
    from .evidence import EvidenceRepository


class BrowserFallbackLike(Protocol):
    def capture(self, fsn: str) -> Awaitable[BrowserCapture]: ...


_BROWSER_FALLBACK_CODES = {
    ErrorCode.GALLERY_NOT_FOUND,
    ErrorCode.GALLERY_AMBIGUOUS,
    ErrorCode.PARTIAL_GALLERY,
}
_BROWSER_PAGE_FALLBACK_CODES = {
    ErrorCode.PAGE_TIMEOUT,
    ErrorCode.HTTP_5XX,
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
_PROVEN_COMPLETE_GALLERY_STRATEGIES = frozenset(
    {
        ExtractionStrategy.EMBEDDED_STATE,
        ExtractionStrategy.DOM_PRIMARY_GALLERY,
    }
)


def _business_result(status: str) -> str:
    if status == JobStatus.YES.value:
        return "Yes"
    if status == JobStatus.NO.value:
        return "No"
    return "Can't Confirm"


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
        evidence_repository: EvidenceRepository | None = None,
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
        self.evidence_repository = evidence_repository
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
        capture: BrowserCapture | None = None

        stage_started = time.monotonic()
        snapshot: PageSnapshot | None = None
        try:
            snapshot = await self.page_client.fetch(fsn)
        except PipelineError as page_error:
            if page_error.code not in _BROWSER_PAGE_FALLBACK_CODES or self.browser_fallback is None:
                raise
        finally:
            _add_timing(metrics, Stage.PAGE_FETCH, time.monotonic() - stage_started)
        if snapshot is None:
            capture = await self._capture_browser(fsn, metrics)
            snapshot = capture.snapshot

        stage_started = time.monotonic()
        try:
            verified = verify_product_identity(snapshot)
        except PipelineError as identity_error:
            if (
                identity_error.code is not ErrorCode.PRODUCT_IDENTITY_MISSING
                or self.browser_fallback is None
                or capture is not None
            ):
                raise
            capture = await self._capture_browser(fsn, metrics)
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
            capture = await self._capture_browser(fsn, metrics)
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
        self._validate_gallery_contract(fsn, verified.active_fsn, gallery)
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

        positive_evidence: Mapping[str, Any] | None = None
        for media in gallery.accepted:
            self.store.heartbeat(fsn)
            fetch_started = time.monotonic()
            downloaded = await self.image_fetcher.fetch(media)
            _add_timing(metrics, Stage.IMAGE_DOWNLOAD, downloaded.elapsed_seconds)
            _add_timing(metrics, Stage.IMAGE_DECODE, downloaded.decode_elapsed_seconds)
            metrics.images_downloaded += 1
            url_hash = hashlib.sha256(media.normalized_url.encode()).hexdigest()
            if self.evidence_repository is not None:
                self.evidence_repository.retain_review_image(fsn, downloaded)

            moderate_result: OCRDetectionResult | None = None
            cached = self.store.get_ocr_cache(downloaded.sha256, self.detector.fingerprint)
            if cached is not None:
                metrics.cache_hits += 1
                if cached.detected:
                    contextual = self._contextualize_positive(
                        fsn,
                        downloaded,
                        result=None,
                        detector_evidence=cached.evidence,
                        cache_hit=True,
                    )
                    self.store.save_image_state(
                        fsn,
                        media.gallery_index,
                        "OCR_CACHE_HIT",
                        normalized_url_hash=url_hash,
                        image_sha256=downloaded.sha256,
                        ocr_fingerprint=self.detector.fingerprint,
                        ocr_detected=True,
                        elapsed_ms=(time.monotonic() - fetch_started) * 1000,
                        evidence=contextual,
                    )
                    metrics.early_stop = True
                    positive_evidence = contextual
                    break
                moderate_evidence = dict(cached.evidence)
            else:
                ocr_started = time.monotonic()
                moderate_result = await self._run_ocr(downloaded.content, media.gallery_index)
                metrics.images_ocr_processed += 1
                metrics.ocr_invocations += len(moderate_result.attempts)
                _add_timing(metrics, Stage.OCR, time.monotonic() - ocr_started)
                moderate_evidence = moderate_result.to_dict(include_attempts=True)
                moderate_evidence["cache_role"] = "moderate_screen"
                self.store.put_ocr_cache(
                    downloaded.sha256,
                    self.detector.fingerprint,
                    moderate_result.detected,
                    moderate_evidence,
                    elapsed_ms=moderate_result.elapsed_seconds * 1000,
                )
                if moderate_result.detected:
                    contextual = self._contextualize_positive(
                        fsn,
                        downloaded,
                        result=moderate_result,
                        detector_evidence=moderate_evidence,
                        cache_hit=False,
                    )
                    self.store.save_image_state(
                        fsn,
                        media.gallery_index,
                        "OCR_POSITIVE",
                        normalized_url_hash=url_hash,
                        image_sha256=downloaded.sha256,
                        ocr_fingerprint=self.detector.fingerprint,
                        ocr_detected=True,
                        elapsed_ms=(time.monotonic() - fetch_started) * 1000,
                        evidence=contextual,
                    )
                    metrics.early_stop = True
                    positive_evidence = contextual
                    break

            # A moderate negative is a screen, never a definitive decision. A
            # current larger asset must be fetched and checked (or prove byte-
            # identical to the moderate asset) before this image can support No.
            if not self.config.high_resolution_recheck:
                raise PipelineError(
                    ErrorCode.PARTIAL_GALLERY,
                    "High-resolution negative recheck is disabled",
                    stage=Stage.OCR,
                    retryable=False,
                    image_index=media.gallery_index,
                )
            if media.original_url is None and max(downloaded.width, downloaded.height) < (
                self.config.high_image_size
            ):
                raise PipelineError(
                    ErrorCode.PARTIAL_GALLERY,
                    "Gallery image has no source URL for required high-resolution recheck",
                    stage=Stage.OCR,
                    retryable=True,
                    image_index=media.gallery_index,
                )
            high_url = (
                media.normalized_url
                if media.original_url is None
                else canonical_gallery_url(media.original_url, self.config.high_image_size)
            )
            if high_url == media.normalized_url:
                high_downloaded = downloaded
            else:
                high_media = replace(media, normalized_url=high_url)
                high_downloaded = await self.image_fetcher.fetch(high_media)
                metrics.images_downloaded += 1
                metrics.high_resolution_fetches += 1
                _add_timing(metrics, Stage.IMAGE_DOWNLOAD, high_downloaded.elapsed_seconds)
                _add_timing(metrics, Stage.IMAGE_DECODE, high_downloaded.decode_elapsed_seconds)
                if self.evidence_repository is not None:
                    self.evidence_repository.retain_review_image(fsn, high_downloaded)

            final_result: OCRDetectionResult | None = moderate_result
            final_evidence: dict[str, Any]
            final_cache_hit = cached is not None and high_downloaded.sha256 == downloaded.sha256
            if high_downloaded.sha256 == downloaded.sha256:
                final_evidence = dict(moderate_evidence)
            else:
                high_cached = self.store.get_ocr_cache(
                    high_downloaded.sha256, self.detector.fingerprint
                )
                if high_cached is not None:
                    metrics.cache_hits += 1
                    final_cache_hit = True
                    final_result = None
                    final_evidence = dict(high_cached.evidence)
                    final_detected = high_cached.detected
                else:
                    ocr_started = time.monotonic()
                    final_result = await self._run_ocr(high_downloaded.content, media.gallery_index)
                    metrics.images_ocr_processed += 1
                    metrics.ocr_invocations += len(final_result.attempts)
                    _add_timing(metrics, Stage.OCR, time.monotonic() - ocr_started)
                    final_detected = final_result.detected
                    final_evidence = final_result.to_dict(include_attempts=True)
                    final_evidence["cache_role"] = "high_resolution_decision"
                    self.store.put_ocr_cache(
                        high_downloaded.sha256,
                        self.detector.fingerprint,
                        final_detected,
                        final_evidence,
                        elapsed_ms=final_result.elapsed_seconds * 1000,
                    )
            if high_downloaded.sha256 == downloaded.sha256:
                if moderate_result is not None:
                    final_detected = moderate_result.detected
                elif cached is not None:
                    final_detected = cached.detected
                else:  # pragma: no cover - guarded by the screen branches above
                    raise RuntimeError("Moderate OCR decision disappeared")

            final_evidence["resolution_policy"] = {
                "moderate_image_sha256": downloaded.sha256,
                "moderate_dimensions": [downloaded.width, downloaded.height],
                "high_image_sha256": high_downloaded.sha256,
                "high_dimensions": [high_downloaded.width, high_downloaded.height],
                "high_resolution_complete": True,
                "same_bytes": high_downloaded.sha256 == downloaded.sha256,
            }
            if (
                not final_detected
                and max(high_downloaded.width, high_downloaded.height)
                <= max(downloaded.width, downloaded.height)
                < self.config.high_image_size
            ):
                raise PipelineError(
                    ErrorCode.PARTIAL_GALLERY,
                    "Required high-resolution recheck did not return a larger image",
                    stage=Stage.OCR,
                    retryable=True,
                    image_index=media.gallery_index,
                )
            contextual_evidence: Mapping[str, Any] = final_evidence
            if final_detected:
                contextual_evidence = self._contextualize_positive(
                    fsn,
                    high_downloaded,
                    result=final_result,
                    detector_evidence=final_evidence,
                    cache_hit=final_cache_hit,
                )
            self.store.save_image_state(
                fsn,
                media.gallery_index,
                (
                    "OCR_CACHE_HIT"
                    if final_cache_hit
                    else "OCR_POSITIVE"
                    if final_detected
                    else "OCR_NEGATIVE"
                ),
                normalized_url_hash=url_hash,
                image_sha256=downloaded.sha256,
                ocr_fingerprint=self.detector.fingerprint,
                ocr_detected=final_detected,
                elapsed_ms=(time.monotonic() - fetch_started) * 1000,
                evidence=contextual_evidence,
            )
            if final_detected:
                metrics.early_stop = True
                positive_evidence = contextual_evidence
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

    @staticmethod
    def _validate_gallery_contract(
        requested_fsn: str,
        active_fsn: str,
        gallery: GalleryExtraction,
    ) -> None:
        """Fail closed when an extraction adapter violates the ownership API."""

        if (
            gallery.requested_fsn != requested_fsn
            or gallery.active_fsn != active_fsn
            or gallery.strategy not in _PROVEN_COMPLETE_GALLERY_STRATEGIES
            or not str(gallery.ownership_evidence).strip()
        ):
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Complete gallery provenance did not match the verified active product",
                stage=Stage.GALLERY,
                retryable=False,
            )

        all_media = (*gallery.accepted, *gallery.rejected)
        indices = [item.gallery_index for item in all_media]
        if any(
            not isinstance(index, int) or isinstance(index, bool) or index < 0 for index in indices
        ) or len(indices) != len(set(indices)):
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Complete gallery media indices were invalid or ambiguous",
                stage=Stage.GALLERY,
                retryable=False,
            )
        for item in all_media:
            if (
                item.requested_fsn != requested_fsn
                or item.verified_active_fsn != active_fsn
                or item.extraction_strategy is not gallery.strategy
                or not str(item.source_path).strip()
            ):
                raise PipelineError(
                    ErrorCode.GALLERY_AMBIGUOUS,
                    "Gallery media provenance did not match its complete owned gallery",
                    stage=Stage.GALLERY,
                    retryable=False,
                    image_index=item.gallery_index,
                )
        for item in gallery.accepted:
            if item.media_type is not MediaType.IMAGE or not str(item.acceptance_reason).strip():
                raise PipelineError(
                    ErrorCode.GALLERY_AMBIGUOUS,
                    "Accepted gallery media lacked ordinary-image ownership evidence",
                    stage=Stage.GALLERY,
                    retryable=False,
                    image_index=item.gallery_index,
                )

    async def _capture_browser(self, fsn: str, metrics: FSNMetrics) -> BrowserCapture:
        """Capture browser evidence while recording every attempted fallback."""

        fallback = self.browser_fallback
        if fallback is None:
            raise RuntimeError("Browser fallback was not configured")
        metrics.browser_fallback = True
        browser_started = time.monotonic()
        try:
            return await fallback.capture(fsn)
        finally:
            _add_timing(metrics, Stage.BROWSER, time.monotonic() - browser_started)

    def _contextualize_positive(
        self,
        fsn: str,
        downloaded: DownloadedImage,
        *,
        result: OCRDetectionResult | None,
        detector_evidence: Mapping[str, Any],
        cache_hit: bool,
    ) -> dict[str, Any]:
        """Bind reusable detector evidence to the current FSN/gallery asset."""

        contextual = copy.deepcopy(dict(detector_evidence))
        if cache_hit:
            best = contextual.get("best_evidence")
            if isinstance(best, dict):
                best["cached_image_index"] = best.get("image_index")
                best["image_index"] = downloaded.media.gallery_index
            attempts = contextual.get("attempts")
            if isinstance(attempts, list):
                for attempt in attempts:
                    if isinstance(attempt, dict):
                        attempt["cached_image_index"] = attempt.get("image_index")
                        attempt["image_index"] = downloaded.media.gallery_index
        contextual.update(
            {
                "fsn": fsn,
                "gallery_index": downloaded.media.gallery_index,
                "normalized_image_identity": downloaded.media.normalized_url,
                "image_sha256": downloaded.sha256,
                "source_width": downloaded.width,
                "source_height": downloaded.height,
                "detector_fingerprint": self.detector.fingerprint,
                "cache_hit": cache_hit,
            }
        )
        if self.evidence_repository is not None:
            retained = self.evidence_repository.retain_positive(
                fsn,
                downloaded,
                result,
                detector_evidence=contextual,
            )
            contextual["retained_evidence"] = retained
        return contextual

    async def _run_ocr(
        self, content: bytes, image_index: int, *, high_resolution: bytes | None = None
    ) -> OCRDetectionResult:
        async with self._ocr_semaphore:
            worker = asyncio.create_task(
                asyncio.to_thread(
                    self.detector.detect,
                    content,
                    image_index=image_index,
                    high_resolution_image=high_resolution,
                )
            )
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # asyncio cannot kill a running thread. Keep the OCR capacity
                # occupied until the detector's aggregate budget stops it, so
                # repeated FSN deadlines cannot accumulate unbounded workers.
                await asyncio.gather(worker, return_exceptions=True)
                raise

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
        current_report = reports[current_fsn]
        current_metrics = current_report.metrics
        self.logger.info(
            "progress %d/%d fsn=%s result=%s yes=%d no=%d unresolved=%d avg=%.2fs eta=%.1fs",
            completed,
            len(ordered),
            current_fsn,
            _business_result(current_report.status),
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
                "status": current_report.status,
                "result": _business_result(current_report.status),
                "attempts": current_report.attempts,
                "fsn_elapsed_seconds": current_report.elapsed_seconds,
                "images_accepted": current_metrics.get("images_accepted", 0),
                "ocr_invocations": current_metrics.get(
                    "ocr_invocations",
                    current_metrics.get("images_ocr_processed", 0),
                ),
                "cache_hits": current_metrics.get("cache_hits", 0),
                "browser_fallback": bool(current_metrics.get("browser_fallback", False)),
                "error_code": current_report.error_code,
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
