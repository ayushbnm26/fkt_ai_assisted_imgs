# Flipkart FSN image-compliance invariants

## Objective

For each requested FSN, freshly inspect the active Flipkart product gallery and decide whether any ordinary gallery image contains the anchored phrase `AI assisted`. Accuracy and gallery ownership take priority over speed.

## Non-negotiable result rules

- `Yes`: one verified current-gallery image has confirmed anchored phrase evidence; retain its byte hash, detector fingerprint, OCR evidence, dimensions, gallery index, and evidence crop.
- `No`: exact product identity and complete current ordinary gallery are proven, every distinct accepted image was fetched/decoded/detected successfully (or matched an exact-byte, detector-compatible cache entry), and all are negative.
- `Can't Confirm`: any missing identity/completeness proof, block, timeout, failed fetch/decode/OCR/evidence write, conflict, partial gallery, or exhausted retry.
- An exception, deadline, missing image, or stale result must never become `No`.
- Never scrape page-wide images. Exclude reviews, recommendations, sibling variants, videos, banners, logos, and decorations.

## Commands

```powershell
python -m pytest -q -m "not live"
python -m ruff check .
python -m mypy src
python -m flipkart_ai_assisted inspect-input
python -m flipkart_ai_assisted validate-ocr
python -m flipkart_ai_assisted probe --fsn MATEFGWNWFGUHRX2 --state-db state/probes/MATEFGWNWFGUHRX2/checkpoint.db --log-dir logs/probes/MATEFGWNWFGUHRX2 --artifact-dir artifacts/probes/MATEFGWNWFGUHRX2
python -m flipkart_ai_assisted sample --sample-size 12 --seed 20260713 --state-db state/validation_sample/checkpoint.db --output-dir output/validation_sample --log-dir logs/validation_sample --artifact-dir artifacts/validation_sample
python -m flipkart_ai_assisted validate-output
```

Live tests are opt-in. Keep probes sequential and bounded; never bypass CAPTCHA, 403, 429, or other access controls. Do not start a full 1,800-FSN rehearsal until a 10–15 smoke sample and 40–60 reviewed sample are healthy.

## Business output contract

Daily business workbooks live under `output/runs/<IST_TIMESTAMP>/` with stable aliases under `output/latest/`:

- `ai_assisted_results.xlsx`
- `ai_assisted_yes_only.xlsx`
- `newly_detected_yes.xlsx`
- `no_longer_detected_as_yes.xlsx`

Every workbook has one `Results` sheet and exactly `FSN`, `AI Assisted Image Present?`. The full report contains only `Yes`, `No`, or `Can't Confirm`, never blanks. Diagnostics stay in SQLite/JSON/JSONL/CSV/Markdown or the separate technical unresolved workbook. Publication must be reopen-validated and atomic.

## Production acceptance gates

- Known `img.webp` positive passes, including the moderate-resolution miss/high-resolution recovery regression.
- Offline tests, Ruff, MyPy, and workbook validation pass after the final edit.
- Browser fallback covers eligible transport/extraction failures without bypassing blocks.
- Current-day galleries are refetched; stale FSN decisions and removed positive images cannot influence today.
- Bounded live definitive rate, timing, accepted galleries, all Yes cases, random No cases, and every `Can't Confirm` are reviewed and reported honestly.
- Resume, stale-work recovery, single-writer lock, exact-byte cache invalidation, and previous-good output rollback are demonstrated.
