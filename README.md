# Flipkart FSN “AI assisted” image compliance

This is a read-only, checkpointed daily inspector for Flipkart product-gallery images. For each FSN it produces exactly one business result:

| Result | Meaning |
|---|---|
| `Yes` | A verified current-gallery image contains confirmed, AI-anchored `AI assisted` evidence. One image is sufficient and an evidence crop is retained. |
| `No` | The exact product and complete ordinary gallery are proven, every distinct image completed retrieval/decode/detection or exact-byte cache reuse, and all are negative. |
| `Can't Confirm` | Any identity, completeness, access, timeout, download, decode, OCR, retention, or ambiguity problem remained after safe fallbacks. |

Errors and missing evidence never become `No`. The extractor never gathers page-wide images: videos, reviews, recommendations, sibling variants, banners, and decoration are outside the accepted gallery boundary.

## Windows installation

Use a current 64-bit Python (3.11 or newer; the checked lock was exercised with Python 3.14):

```powershell
cd C:\Users\ayush\Desktop\image_parse
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

Install a 64-bit Tesseract 5 Windows build with English trained data. The Tesseract project points Windows users to the UB Mannheim installer; the current WinGet package can be installed and verified as follows ([Tesseract Windows guidance](https://tesseract-ocr.github.io/tessdoc/Installation.html)):

```powershell
winget install --exact --id UB-Mannheim.TesseractOCR --accept-package-agreements --accept-source-agreements
& 'C:\Program Files\Tesseract-OCR\tesseract.exe' --version
$env:TESSERACT_CMD = 'C:\Program Files\Tesseract-OCR\tesseract.exe'
.\.venv\Scripts\python.exe -m flipkart_ai_assisted validate-ocr
```

A conventional installation under that path is discovered automatically; set `TESSERACT_CMD` or `tesseract_path` when a different location is used.

The command must detect the repository's `img.webp` and pass its operational-resolution regression. Its JSON reports the 832-pixel result, whether high-resolution recovery was required, and the final recovered result; either a failed direct positive or failed recovery makes the command fail. The deterministic suite additionally verifies the two-fetch pipeline policy.

## First bounded verification

```powershell
.\.venv\Scripts\python.exe -m flipkart_ai_assisted inspect-input --input 'flipkart test.xlsx'
.\.venv\Scripts\python.exe -m flipkart_ai_assisted probe --fsn MATEFGWNWFGUHRX2 --state-db state/probes/MATEFGWNWFGUHRX2/checkpoint.db --log-dir logs/probes/MATEFGWNWFGUHRX2 --artifact-dir artifacts/probes/MATEFGWNWFGUHRX2
.\.venv\Scripts\python.exe -m flipkart_ai_assisted daily-run --input 'flipkart test.xlsx' --limit 12
```

For a reviewable validation pack, set `debug_retain_images = true` in a TOML config and pass `--config config.toml` before the command name. This retains accepted images only for the bounded run and produces `artifacts/manual_validation.csv` plus `artifacts/manual_review/index.html`. Normal runs retain only small positive evidence crops.

Do not proceed directly from a unit-test pass to all 1,825 FSNs. Review a 10-15 FSN smoke run, then a seeded 40-60 FSN `sample` run, all predicted Yes cases, at least 15 No cases, and every `Can't Confirm` case. `daily-run --limit N` deliberately selects the first N unique FSNs; use `sample --seed ...` when seeded random membership is required.

## Daily production command

The full input requires both safety confirmations:

```powershell
.\.venv\Scripts\python.exe -m flipkart_ai_assisted --config config.toml daily-run --full-run --confirm-full-run
```

`daily-run` creates a new Asia/Kolkata timestamp and a fresh checkpoint. It refetches every selected product/gallery, imports only detector-compatible exact-byte OCR cache entries from the prior checkpoint, and never imports prior FSN results. A controlled second pass uses lower concurrency, fresh clients, and longer bounded timeouts only for safely retryable technical failures. It does not retry CAPTCHA, 403, 429, or product-identity conflicts as a bypass.

Validate the latest full and Yes-only workbooks against the newest checkpoint:

```powershell
.\.venv\Scripts\python.exe -m flipkart_ai_assisted --config config.toml validate-output
```

Retry unresolved work inside the same dated snapshot:

```powershell
.\.venv\Scripts\python.exe -m flipkart_ai_assisted --config config.toml retry-unresolved
```

For a scope above the configured `development_limit` (default 20; hard maximum 60), add both `--full-run --confirm-full-run`. Retrying the newest unresolved daily run updates its original dated snapshot; it does not create a fake new day containing stale definitive rows.

## Business outputs

Each successful publication writes a dated snapshot and stable latest aliases. A later `retry-unresolved` revision keeps the same dated identity and republishes that snapshot atomically.

```text
output/
├── runs/<IST_TIMESTAMP>/
│   ├── ai_assisted_results.xlsx
│   ├── ai_assisted_yes_only.xlsx
│   ├── newly_detected_yes.xlsx
│   ├── no_longer_detected_as_yes.xlsx
│   └── run_manifest.json
└── latest/
    ├── ai_assisted_results.xlsx
    ├── ai_assisted_yes_only.xlsx
    ├── newly_detected_yes.xlsx
    ├── no_longer_detected_as_yes.xlsx
    └── run_manifest.json
```

Every business XLSX has exactly one `Results` worksheet and exactly these headers:

```text
FSN | AI Assisted Image Present?
```

The full report preserves source row order and duplicates. The Yes-only report contains only current `Yes` rows. `no_longer_detected_as_yes.xlsx` means the current value is not `Yes`; that value may be `No` or `Can't Confirm`, so it is not by itself proof that a watermark was removed. Comparison files are empty, valid two-column workbooks when no previous successful daily publication exists; `run_manifest.json` records that comparison was unavailable. Technical error details remain in SQLite, JSON/CSV/Markdown artifacts, structured logs, and the separate `unresolved_fsn.xlsx` diagnostic workbook.

Workbook publication writes same-directory temporary files, flushes them, reopens and validates structure/order/results, then atomically replaces public names. A durable transaction journal and backups restore the entire previous-good set after a caught failure or an interrupted publication. Literal string cells prevent formula injection.

## Other commands

```powershell
# Deterministic workbook sample
python -m flipkart_ai_assisted sample --sample-size 12 --seed 20260713 --state-db state/validation_sample/checkpoint.db --output-dir output/validation_sample --log-dir logs/validation_sample --artifact-dir artifacts/validation_sample

# One FSN with isolated state/output paths
python -m flipkart_ai_assisted probe --fsn MTPG4XU3JQNGNEQT --state-db state/probes/MTPG4XU3JQNGNEQT/checkpoint.db --log-dir logs/probes/MTPG4XU3JQNGNEQT --artifact-dir artifacts/probes/MTPG4XU3JQNGNEQT

# Existing bounded workflow/resume
python -m flipkart_ai_assisted run --limit 12
python -m flipkart_ai_assisted run --resume

# Conservative second pass for a non-daily bounded checkpoint
python -m flipkart_ai_assisted retry-failed --state-db state/validation_sample/checkpoint.db --output-dir output/validation_sample --log-dir logs/validation_sample --artifact-dir artifacts/validation_sample

# Re-project a legacy/current checkpoint to a non-daily directory
python -m flipkart_ai_assisted export --state-db state/checkpoint.db --output-dir output/manual
```

`sample` always keeps the first four unique workbook FSNs and fills the remaining
slots with seeded random members. Use repeatable `--include-fsn FSN` options to
force known regression products into that same fixed-size sample. Forced FSNs are
normalized, must exist in the workbook, and consume available non-leading slots;
the command fails before network work if the first four plus forced members cannot
fit. Identical input, seed, sample size, and included FSNs produce identical
membership, and processing remains in workbook order.

`retry-failed` applies the same lower-concurrency, longer-timeout allowlist to a
non-daily bounded checkpoint. It preserves the original durable selection and
attempt rows, and will not retry CAPTCHA, 403/429, identity conflicts, or other
non-transient failures. Dated production snapshots use `retry-unresolved` so the
original daily timestamp and atomic business publication are also preserved.

## Configuration

Copy `config.example.toml` to `config.toml` and adjust paths and conservative resource limits. `development_limit` defaults to 20 and can be raised only as far as the hard 60-FSN validation ceiling. Important controls include separate page/image/browser/OCR concurrency, per-operation timeouts, a per-image aggregate OCR budget, the enclosing FSN deadline, byte/pixel/gallery limits, OCR regions/thresholds, and the reviewed Flipkart/Flixcart allowlists.

Meaning-bearing extraction, detector, dependency, traineddata, ROI, threshold, resolution, and allowlist identities participate in cache/checkpoint fingerprints. Operational paths and concurrency can change without relabelling evidence. Secrets and seller credentials are neither required nor stored.

## Tests and release checks

```powershell
python -m pytest -q -m 'not live'
python -m ruff check .
python -m mypy src
```

Live tests are opt-in and bounded:

```powershell
$env:RUN_LIVE_FLIPKART_TESTS = '1'
python -m pytest -q -m live
```

The system does not solve CAPTCHAs, rotate proxies, use stealth plugins, or evade site controls. Stop or cool down after blocking/rate-limit responses.

## Current evidence limits

The deterministic suite covers the decision asymmetry, extraction boundaries, high-resolution regression, exact-byte cache invalidation, recovery, and workbook contract; its final result must still be recorded after the last source edit. It does not by itself prove production OCR accuracy. The repository initially contained only one labelled real positive and no representative labelled negative corpus; current live markup and a visually reviewed 40-60 FSN sample are required before declaring the production acceptance gates met. See `docs/VALIDATION.md` for the review protocol and `docs/OPERATIONS.md` for recovery/Task Scheduler guidance.
