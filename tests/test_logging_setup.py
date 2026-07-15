from __future__ import annotations

import logging

from flipkart_ai_assisted.logging_setup import ConsoleFormatter


def test_console_progress_formatter_prints_one_clean_fsn_line() -> None:
    record = logging.LogRecord(
        "flipkart_ai_assisted.pipeline",
        logging.INFO,
        __file__,
        10,
        "progress",
        (),
        None,
    )
    record.event = "progress"
    record.completed = 7
    record.requested = 12
    record.current_fsn = "MTPG4XU3JQNGNEQT"
    record.result = "Can't Confirm"
    record.status = "PARTIAL"
    record.attempts = 3
    record.fsn_elapsed_seconds = 67.2
    record.images_accepted = 4
    record.ocr_invocations = 18
    record.cache_hits = 2
    record.yes = 1
    record.no = 5
    record.unresolved = 1
    record.eta_seconds = 92
    record.error_code = "PARTIAL_GALLERY"

    line = ConsoleFormatter().format(record)

    assert line == (
        "[7/12] FSN MTPG4XU3JQNGNEQT | Can't Confirm | 1m 07s | attempts 3 | "
        "images 4 | OCR 18 | cache 2 | totals Yes 1, No 5, Can't Confirm 1 | "
        "ETA 1m 32s | PARTIAL_GALLERY"
    )


def test_console_formatter_keeps_non_progress_messages_short() -> None:
    record = logging.LogRecord(
        "flipkart_ai_assisted.pipeline",
        logging.WARNING,
        __file__,
        10,
        "checkpoint Excel export failed: workbook is open",
        (),
        None,
    )

    assert ConsoleFormatter().format(record) == (
        "WARNING: checkpoint Excel export failed: workbook is open"
    )
