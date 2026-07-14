# Validation summary

Validated on 2026-07-13. This evidence covers the implementation, deterministic suite, one isolated probe, and one deterministic 12-FSN sample. The full 1,825-FSN workload was not executed.

## Input and OCR

- `flipkart test.xlsx`: 1,825 rows, 1,825 unique valid FSNs, no duplicate/empty/invalid/whitespace rows.
- Source SHA-256 before and after: `fcac8fe71725426880c86fb26fa9b8bc1253e64cb20681ed7f3fbfc0f5f40385`.
- `img.webp`: detected `Yes`; raw OCR `Al assisted`, normalized `aiassisted`, similarity 100, Tesseract confidence 93.
- No independently labeled negative image was supplied, so no negative accuracy-rate claim is made. Automated tests exercise deterministic negative/confusion/threshold/timeout/failure cases.

## Automated validation

- Offline pytest: 170 passed, 1 live-only test deselected in 6.22 seconds.
- Live pytest: 1 passed, 170 deselected in 10.99 seconds.
- Recovery/lock/publication selection: 18 passed, 27 deselected in 1.72 seconds.
- Ruff lint/format: clean.
- Strict mypy: no issues in 18 source files.

## Live extraction evidence

The isolated probe for `MATEFGWNWFGUHRX2` succeeded against live Flipkart and produced definitive `NO` in 6.451 seconds. Exact identity and the owned embedded-state gallery were verified. Five ordered media entries were discovered: four accepted product images and one explicitly rejected YouTube item. All four images downloaded, decoded, and completed OCR-negative; no browser fallback was needed.

## Deterministic sample

- Run ID: `e96b688755384fdb85ebd344e85db7ef`
- Seed: `20260713`
- Wall time: 71.626 seconds
- Outcomes: `NO=2`, `PARTIAL=2`, `BLOCKED=2`, `RETRYABLE_ERROR=6`
- Per-FSN minimum/average/median/p95/maximum: 14.468/20.637/17.616/32.217/32.217 seconds
- Accepted images: 10 total, 0.833 average per selected FSN
- OCR calls: 10 total, 0.833 average per selected FSN
- Browser fallback: 4 FSNs, 26.059-second mean
- Request-only: 8 FSNs, 17.926-second mean
- Slowest FSN: `PLWHB5UANNE3XHTM`, 32.217 seconds, retry plus unresolved JSON-LD/gallery mismatch
- No positive, early-stop, or cache-hit event occurred, so this sample cannot measure those two optimization benefits.

Every timeout/mismatch/ambiguous gallery remained unresolved. The two `No` values came only from complete ownership-verified galleries whose accepted images all completed OCR-negative.

## Durable state and Excel

- SQLite integrity: `ok`; WAL active; 1,825 jobs; 29 attempt rows; no open attempt or `IN_PROGRESS` row.
- Partial workbook: 1,825 source-ordered rows, exactly two `No` cells and 1,823 blanks.
- Unresolved workbook: 1,823 rows.
- Official workbook: intentionally absent because the checkpoint is not definitive.
- Export publication uses validated same-directory temporary files, atomic replacement, non-destructive previous-good backups, and a durable publishing/committed recovery journal.
- Recovery, resume, stale-work, process-lock, locked-output, pair rollback, and abrupt-publication paths are deterministically tested.

See `commands_used.txt` for the exact bounded, resume, retry, and guarded full-run commands.

