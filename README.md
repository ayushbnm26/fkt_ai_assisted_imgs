# Flipkart FSN “AI assisted” image detector

This project inspects the active product gallery for each Flipkart FSN and reports whether any ordinary product image contains the lower-right `AI assisted` watermark. It is deliberately conservative: `No` means the complete, ownership-verified gallery was processed successfully and every distinct accepted image was negative. A timeout, blocked page, ambiguous gallery, missing image, decode error, or OCR error remains unresolved.

The canonical state is SQLite. Excel files are validated projections of that state; they are not the checkpoint.

> **Full-run safety:** development commands refuse more than 20 FSNs. Do not casually run all 1,825 workbook FSNs. A full run requires both `--full-run` and `--confirm-full-run`, and should be attempted only after reviewing a current bounded sample, unresolved causes, timing, and Flipkart’s access response.

## What the decision means

| Durable state | Excel value | Meaning |
|---|---|---|
| `YES` | `Yes` | At least one accepted active-gallery image produced confirmed OCR evidence. Processing stops at the first confirmation. |
| `NO` | `No` | The gallery was proven complete and owned by the requested FSN, and every distinct accepted image completed as OCR-negative. |
| `PENDING`, `IN_PROGRESS`, `RETRYABLE_ERROR`, `TERMINAL_ERROR`, `BLOCKED`, `PARTIAL` | blank in partial output | Work is incomplete or cannot be trusted. It must never be represented as `No`. |

Videos are recorded as rejected gallery media and never sent to OCR. Recommendations, variants, review uploads, logos, banners, and unrelated DOM images are outside the accepted gallery boundary.

## Requirements

- Windows 10 or 11.
- Python 3.11 or later.
- Tesseract OCR 5.x with English trained data.
- Network access to Flipkart product pages, fallback Flipkart/Flixcart resources, and the exact configured image CDN hosts.
- A Playwright Chromium installation for bounded browser fallback.

The supplied project uses the standard-library SQLite and `argparse`, plus pinned runtime packages in `pyproject.toml`. The source workbook and `calc.ipynb` are inputs/evidence and must not be edited by the application.

Upstream setup references: [Python for Windows](https://www.python.org/downloads/windows/), [Playwright for Python installation](https://playwright.dev/python/docs/intro), and [Tesseract installation](https://tesseract-ocr.github.io/tessdoc/Installation.html).

## Windows installation

Run these commands from the repository root in PowerShell:

```powershell
py -3.11 -m venv .venv
Set-ExecutionPolicy -Scope Process Bypass
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
python -m playwright install chromium
```

Install a Windows Tesseract 5.x distribution, including English language data. The common system location is:

```text
C:\Program Files\Tesseract-OCR\tesseract.exe
```

Verify the executable directly:

```powershell
& "C:\Program Files\Tesseract-OCR\tesseract.exe" --version
```

Tesseract discovery uses this order:

1. the CLI `--tesseract` value or TOML `tesseract_path`;
2. `TESSERACT_CMD`, then `TESSERACT_PATH`;
3. `tesseract` on `PATH`;
4. conventional `Program Files` and per-user Windows locations.

An explicit but invalid path fails immediately. To use the environment instead of a CLI flag:

```powershell
$env:TESSERACT_CMD = "C:\Program Files\Tesseract-OCR\tesseract.exe"
```

## First verification

The workbook in this workspace is named `flipkart test.xlsx`. Inspect it without modifying it:

```powershell
python -m flipkart_ai_assisted inspect-input --input "flipkart test.xlsx"
```

The command prints the workbook SHA-256, selected sheet, headers, row counts, duplicate/invalid counts, and the first rows. It opens the file read-only and hashes it before and after parsing.

Validate the supplied positive OCR image:

```powershell
python -m flipkart_ai_assisted validate-ocr --tesseract "C:\Program Files\Tesseract-OCR\tesseract.exe"
```

If an independently sourced, known-negative product image is available, include it:

```powershell
python -m flipkart_ai_assisted validate-ocr --negative "C:\validation\known-negative.jpg"
```

Without `--negative`, the command explicitly reports that no genuine negative claim was made. A synthetic blank is useful for automated mechanics but is not a representative false-positive benchmark.

## Configuration

Copy `config.example.toml` and pass it before the subcommand:

```powershell
Copy-Item config.example.toml config.local.toml
python -m flipkart_ai_assisted --config config.local.toml inspect-input
```

For a Windows executable path, a TOML literal string avoids backslash escaping:

```toml
tesseract_path = 'C:\Program Files\Tesseract-OCR\tesseract.exe'
```

CLI values override TOML values. The defaults come from `AppConfig`; important settings are:

| Setting | Default | Purpose |
|---|---:|---|
| `input_path` | `flipkart test.xlsx` | Source workbook; never modified. |
| `output_dir` | `output` | Excel, JSON, and timing projections. |
| `state_db_path` | `state/checkpoint.db` | Canonical checkpoint database. |
| `log_dir` / `artifact_dir` | `logs` / `artifacts` | Operational logs and Markdown evidence. |
| `positive_sample_path` | `img.webp` | Supplied known-positive OCR validation image. |
| `tesseract_path` | unset | Explicit OCR executable; otherwise use discovery. |
| `sample_size` / `sample_seed` | `12` / `20260713` | Deterministic bounded selection. |
| `development_limit` | `20` | Hard guard unless both full-run confirmations are active; validation forbids raising it above 20. |
| `page_concurrency` | `4` | Concurrent FSN workers and page connection bound. |
| `image_concurrency` | `8` | Global image connection bound. |
| `browser_concurrency` | `1` | Concurrent fallback pages. |
| `ocr_workers` | `2` | Concurrent Tesseract work. |
| `connect_timeout_seconds` | `5` | HTTP connection/pool timeout. |
| `read_timeout_seconds` | `15` | Product-page read timeout. |
| `image_timeout_seconds` | `10` | Whole image redirect/stream/decode operation timeout. |
| `decode_timeout_seconds` | `5` | Caller-side wait bound for raster decode work. |
| `navigation_timeout_seconds` | `15` | Browser navigation timeout. |
| `gallery_timeout_seconds` | `10` | Browser evidence/render timeout. |
| `ocr_timeout_seconds` | `5` | Per-Tesseract invocation timeout. |
| `fsn_deadline_seconds` | `45` | Hard deadline that encloses retries for one FSN. |
| `cleanup_grace_seconds` | `3` | Resource/stale-work cleanup allowance. |
| `retry_count` | `2` | Additional retryable attempts. |
| `base_retry_delay_seconds` | `0.75` | Exponential retry-delay base before jitter. |
| `export_interval` | `25` | Periodic Excel projection interval. |
| `max_page_bytes` | `5 MiB` | Accepted HTML/individual browser-JSON cap; see post-read caveat below. |
| `max_browser_json_bytes` | `10 MiB` | Aggregate accepted browser JSON cap. |
| `max_browser_json_responses` | `32` | Browser JSON response-count cap. |
| `max_image_bytes` | `20 MiB` | Per-image download bound. |
| `max_image_pixels` | `40,000,000` | Decoded raster bound. |
| `min_image_dimension` | `100` | Reject tiny images that are unreliable OCR inputs. |
| `max_gallery_images` | `40` | Complete-gallery safety limit. |
| `moderate_image_size` / `high_image_size` | `832` / `1500` | First-pass asset and later borderline-negative recheck dimensions. |
| `ocr_rois` | three lower-right ratios | Notebook-derived crops. |
| `ocr_upscale_factor` | `4` | Base preprocessing enlargement. |
| `ocr_match_threshold` | `90` | Confirmed positive similarity threshold. |
| `ocr_borderline_threshold` | `78` | Triggers a separate higher-scale confirmation attempt. |
| `debug_retain_images` | `false` | Reserved diagnostic policy; normal operation retains no image collection. |
| `log_level` | `INFO` | Package logging threshold for console and file records. |
| `headless` | `true` | Browser visibility; `--headed` overrides it. |
| `user_agent` | configured desktop UA | Centralized HTTP/browser user-agent value. |
| `allowed_page_hosts` | `flipkart.com`, `www.flipkart.com` | Exact product-page destination boundary. |
| `allowed_media_host_suffixes` | three observed `flixcart.com` hosts | Exact current image destination boundary. |
| `full_run` / `confirm_full_run` | `false` / `false` | Both must be true to exceed 20 FSNs. |

The media host allowlist and page host allowlist are security boundaries, not performance knobs. Do not broaden them merely to make a failing URL pass. Unknown TOML keys and invalid values fail fast. Settings without a CLI flag remain configurable in TOML.

The checkpoint refuses a changed workbook, application version, extraction-adapter version, OCR fingerprint, or semantic configuration. Semantic configuration covers image acceptance/size limits, gallery limits/resolutions, OCR ROIs/scales/thresholds, and page/media allowlists. Operational controls such as concurrency, most network/browser timeouts, retry delay/count, report paths, log level, and the full-run booleans may change without invalidating committed meaning. `ocr_timeout_seconds` is part of the separate OCR fingerprint. A resumed active scope restores its stored selection, seed, and absolute attempt ceiling rather than silently expanding retries from a new config.

## Commands

The following examples are single-line PowerShell commands. Put the root `--config` option before the subcommand when using it.

### Inspect input

```powershell
python -m flipkart_ai_assisted inspect-input --input "flipkart test.xlsx"
```

Use `--sheet "Sheet1"` to select a non-default worksheet.

### Validate OCR

```powershell
python -m flipkart_ai_assisted validate-ocr --positive "img.webp" --tesseract "C:\Program Files\Tesseract-OCR\tesseract.exe"
```

### Probe one FSN

Keep the supplementary probe in a separate checkpoint because it is not a workbook projection:

```powershell
python -m flipkart_ai_assisted probe --fsn MATEFGWNWFGUHRX2 --state-db state/probe_checkpoint.db --output-dir output/probe --log-dir logs/probe --artifact-dir artifacts/probe
```

`probe` writes run reports and durable state but no workbook, because no input manifest/order is bound.

When no TOML or path overrides are supplied, the CLI automatically isolates a probe under `state/probes/<FSN>/checkpoint.db` with matching FSN-scoped output/log/artifact directories. The explicit paths above make that isolation visible. A probe checkpoint stores FSN/application/adapter/config/OCR provenance, rejects incompatible reuse, and cannot later be bound as a workbook checkpoint.

### Run the deterministic 12-FSN sample

```powershell
python -m flipkart_ai_assisted sample --input "flipkart test.xlsx" --sample-size 12 --seed 20260713 --state-db state/checkpoint.db --output-dir output --log-dir logs --artifact-dir artifacts
```

Selection consists of the first four unique valid FSNs plus eight seeded random members. Membership is seed-determined; processing/report order follows workbook order. Exact FSNs and row numbers are written to `output/run_summary.json` and `artifacts/sample_run_report.md`.

Because the checkpoint is bound to the complete source workbook, the unselected rows remain `PENDING`. A bounded sample therefore produces `output/ai_assisted_results_partial.xlsx` and `output/unresolved_fsn.xlsx`, not the official final workbook. This is expected.

### Run the first N unique FSNs

```powershell
python -m flipkart_ai_assisted run --input "flipkart test.xlsx" --limit 5
```

`N` must be 1–20. This is a bounded development run, and its workbook projection is partial for the same reason as a sample.

### Resume the durable active scope

```powershell
python -m flipkart_ai_assisted run --input "flipkart test.xlsx" --resume --state-db state/checkpoint.db
```

The latest sample/run selection, seed, and absolute attempt ceiling are stored in SQLite. Resume skips immutable `YES`/`NO` jobs and reclaims eligible `PARTIAL` or retryable work subject to that stored limit. It refuses a changed workbook, application/adapter/OCR version, or semantically incompatible configuration.

### Retry retryable and partial jobs

```powershell
python -m flipkart_ai_assisted retry-failed --state-db state/checkpoint.db
```

This command selects `RETRYABLE_ERROR` and `PARTIAL` jobs, preserves attempt history, and adds a bounded retry allowance. It does not automatically retry `BLOCKED` or `TERMINAL_ERROR`; those require investigation. If a reviewed production retry selection is over 20, pass both `--full-run` and `--confirm-full-run` to `retry-failed` (or set both in TOML).

### Export current SQLite state

```powershell
python -m flipkart_ai_assisted export --state-db state/checkpoint.db --output-dir output
```

The exporter reconstructs original row order from the bound manifest. It writes to same-directory temporary files, flushes, reopens and validates them, then uses atomic replacement. A durable publication journal and non-destructive backups preserve the previous output set until the new official or partial/unresolved generation commits; the next export deterministically recovers an interrupted publication. If Excel locks a destination, SQLite remains authoritative; close Excel and rerun `export`.

### Confirmed full run

Do not execute this during development. Before considering it, archive the sample artifacts, review every unresolved code, verify source SHA-256, verify current extraction fixtures against a live probe, and choose conservative concurrency from measured sample timings.

```powershell
python -m flipkart_ai_assisted run --input "flipkart test.xlsx" --full-run --confirm-full-run --state-db state/checkpoint.db
```

Both flags are mandatory. Omitting either keeps the 20-FSN hard guard active.

## Outputs

| Path | Role |
|---|---|
| `state/checkpoint.db` | Canonical input manifest, jobs, attempts, per-image state, OCR cache, and active scope. |
| `state/checkpoint.db.lock` | Live process ownership; normally removed on clean exit. |
| `state/checkpoint.db.lock.guard` | Persistent one-byte OS-lock target. Its existence is normal; ownership is the byte-range lock, not file presence. |
| `output/ai_assisted_results.xlsx` | Official two-column workbook, created only when every source row is definitive. |
| `output/ai_assisted_results_partial.xlsx` | Source-order projection with unresolved result cells blank. |
| `output/unresolved_fsn.xlsx` | Status, attempts, error code, and sanitized message for unresolved source rows. |
| `output/run_summary.json` | Replaceable latest-run alias: selection, per-FSN status/metrics, recovery, and timing statistics. |
| `output/timings.csv` | Replaceable latest-run alias for per-FSN/stage timings and counters. |
| `output/runs/<run_id>/run_summary.json` | Immutable JSON report for a newly completed run. |
| `output/runs/<run_id>/timings.csv` | Immutable timing report for that run. |
| `logs/run.jsonl` | Structured progress/error log. |
| `logs/application.log` | Human-readable log. |
| `artifacts/sample_run_report.md` | Replaceable latest-run alias for the compact Markdown report. |
| `artifacts/runs/<run_id>/sample_run_report.md` | Immutable Markdown report for a newly completed run. |

The official workbook has exactly one `Results` sheet and exactly these columns:

1. `FSN`
2. `AI Assisted Image Present?`

Its result cells contain only `Yes` or `No`. Diagnostics remain outside it. The exporter preserves every original source row and source order, including duplicates.

## Verification and tests

Run deterministic checks after installation or code/config changes:

```powershell
python -m pytest -q -m "not live"
python -m ruff check .
python -m ruff format --check .
python -m mypy src
```

The live browser test is opt-in and accesses the current site:

```powershell
$env:RUN_LIVE_FLIPKART_TESTS = "1"
python -m pytest -q -m live
Remove-Item Env:RUN_LIVE_FLIPKART_TESTS
```

Do not infer the final offline-suite pass count from this README. Record stdout from the actual release run in `artifacts/test_summary.txt`; live and sample outcomes belong in the generated JSON/CSV/Markdown reports. The complete validation and interruption procedures are in [docs/VALIDATION.md](docs/VALIDATION.md).

## Validated bounded snapshot (2026-07-13)

This is measured evidence for the named run and site state, not a guarantee for a later run.

- Input: 1,825 rows and 1,825 unique valid FSNs; no duplicates, empty cells, or invalid cells. SHA-256: `fcac8fe71725426880c86fb26fa9b8bc1253e64cb20681ed7f3fbfc0f5f40385`.
- OCR positive `img.webp`: raw `Al assisted`, normalized `aiassisted`, similarity 100, Tesseract confidence 93.
- Final opt-in live browser test: 1 passed, 170 deselected in 10.99 seconds.
- Explicit probe `MATEFGWNWFGUHRX2` (also workbook row 888, but processed in isolated probe state): `NO` in 6.451 seconds. Its complete embedded-state gallery contained five media entries: four accepted images and one rejected YouTube video; all four images completed OCR.
- Deterministic sample run ID `e96b688755384fdb85ebd344e85db7ef`, seed `20260713`: 71.626 seconds wall time. Statuses were `NO=2`, `PARTIAL=2`, `BLOCKED=2`, `RETRYABLE_ERROR=6`. Per-FSN min/average/median/p95/max were 14.468/20.637/17.616/32.217/32.217 seconds.
- Across the 12 selected FSNs, accepted images and OCR calls were both 10 total (0.833 average per FSN). Four browser-fallback FSNs averaged 26.059 seconds; eight request-only FSNs averaged 17.926 seconds. The captured latest-attempt stage totals were largest for `gallery` (75.644 seconds, including 75.231 nested browser seconds). The slowest FSN was `PLWHB5UANNE3XHTM` at 32.217 seconds after a retry and an unresolved Product JSON-LD/gallery mismatch. There were no positives/early stops and no cache hits, so this sample provides no measured early-stop or cache benefit.
- Sample projection: 1,825 source rows, 1,823 unresolved rows, partial workbook present, official workbook absent.
- The complete 1,825-FSN workload was not run.

The exact sample selection was:

| Input row | FSN | Status | Error |
|---:|---|---|---|
| 2 | `MTPG4XU3JQNGNEQT` | `PARTIAL` | `PARTIAL_GALLERY` |
| 3 | `PLWHB5UANNE3XHTM` | `PARTIAL` | `PARTIAL_GALLERY` |
| 4 | `CDDHC5D4F6HKE6TS` | `NO` |  |
| 5 | `MTPG4XUN8KH5P5NE` | `BLOCKED` | `GALLERY_AMBIGUOUS` |
| 143 | `MTPGYCBWGCRPU7KA` | `BLOCKED` | `GALLERY_AMBIGUOUS` |
| 560 | `HOLFPH84YD6MGH8Y` | `RETRYABLE_ERROR` | `PAGE_TIMEOUT` |
| 598 | `MATGB8GGTZQKZ8AZ` | `RETRYABLE_ERROR` | `PAGE_TIMEOUT` |
| 981 | `MATFGWJ2S2RSSXCM` | `RETRYABLE_ERROR` | `PAGE_TIMEOUT` |
| 1120 | `CLKGVSJ8BXHZFGYH` | `RETRYABLE_ERROR` | `PAGE_TIMEOUT` |
| 1302 | `XMPGHXMCBHB9ZVVM` | `RETRYABLE_ERROR` | `PAGE_TIMEOUT` |
| 1399 | `PSFFBHZTNBKPHD9Z` | `RETRYABLE_ERROR` | `PAGE_TIMEOUT` |
| 1592 | `BNFGG24B9HZGKRGP` | `NO` |  |

## Troubleshooting

### `Tesseract OCR was not found`

Verify `tesseract.exe --version`, then pass `--tesseract`, set `TESSERACT_CMD`, or add `tesseract_path` to the TOML file. Do not point at the installation directory unless it actually contains `tesseract.exe`.

### Playwright reports a missing browser executable

Activate the same virtual environment used to install the package and run:

```powershell
python -m playwright install chromium
```

Chromium starts lazily only when request-first gallery proof needs browser evidence. A missing bundle therefore surfaces when fallback is first required, not on every request-first success.

### `Checkpoint is already locked`

Check Task Manager for another process using the same state database. A lock from a dead PID on the same host is recovered automatically; malformed locks and locks from another host are intentionally not deleted. The `.lock.guard` file normally remains on disk because the OS byte-range lock is the ownership signal. Never delete either lock file while a writer may still be running.

### Resume says the input or configuration changed

Use the exact workbook bytes and meaning-bearing settings/version that created the checkpoint. Inspect the workbook SHA-256 and compare application, adapter, OCR, image/gallery, and allowlist settings. Operational concurrency/timeouts may be changed deliberately and recorded, but they cannot make old unresolved evidence definitive. Start a new state database only when intentionally beginning a new run; do not overwrite evidence from the old run.

### A result is `BLOCKED`, `PARTIAL`, or `TERMINAL_ERROR`

Read `unresolved_fsn.xlsx`, `run_summary.json`, and the structured log. `GALLERY_AMBIGUOUS`, `PRODUCT_ID_MISMATCH`, and `NO_PRODUCT_IMAGES` are safety stops, not invitations to scrape all page images. Update and revalidate the site adapter only with fresh ownership evidence.

### HTTP 403/429, CAPTCHA, or anti-bot response

Stop increasing concurrency. This project does not solve CAPTCHAs, rotate proxies, use stealth plugins, or bypass controls. Preserve the unresolved state and retry later only when access is permitted.

### Excel export fails because the workbook is open

Close the destination workbook in Excel and run `export` again. Do not delete the SQLite database. A failed replacement does not relabel any FSN and should leave the previous valid destination intact.

### The source workbook is open or changed

The loader reads only the FSN column and fingerprints the file before and after parsing. Close editing applications and restore the exact source file used to bind the checkpoint. The application never needs to save the source workbook.

### A run was interrupted

Committed results remain in SQLite. Run the same `--resume` command. A clean cancellation records active work as unresolved and attempts a final partial projection; an abrupt exit may leave `IN_PROGRESS` rows, which become reclaimable after the stale threshold. Run `export` explicitly if the interruption projection failed. See [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Current limitations and operational risks

- Flipkart markup and embedded-state contracts are volatile. The adapter version is recorded in the checkpoint; unsupported changes stop as unresolved.
- The exact media-host allowlist reflects currently observed gallery delivery hosts. A legitimate new host needs a reviewed code/config change and fresh SSRF/ownership validation.
- The supplied OCR evidence includes one known positive image. It is insufficient by itself to estimate production false-positive/false-negative rates; add representative independent positive and negative images before broad use.
- Playwright starts lazily and routes only credential-free HTTPS Flipkart/Flixcart hostname resources (fonts are also blocked). Site JavaScript still executes inside Chromium, so captured content remains untrusted and an appropriately restricted network environment is prudent.
- Product-page/browser hostname allowlisting relies on system DNS plus TLS and does not perform the media fetcher’s public-IP preflight. The HTTP clients ignore ambient proxy environment variables, but a public-only outbound firewall/proxy is still the strongest deployment boundary.
- Media DNS is checked for global addresses before download, but HTTPX performs its own later resolution. The connection is not pinned to the preflight IP, so DNS rebinding/time-of-check-to-time-of-use risk remains.
- Individual browser response bodies without a trustworthy `Content-Length` are materialized before the post-read byte check. Per-response/count/aggregate caps limit accepted evidence, but the individual post-read check is not a streaming allocation ceiling.
- Raster decode has a bounded caller wait, but Python cannot forcibly terminate an already running Pillow worker thread; the thread can finish after a decode timeout is reported.
- Each Tesseract child process has a hard timeout, but the higher-level detector runs in `asyncio.to_thread`. Cancellation of its await cannot kill that driver thread immediately, so it may finish additional individually bounded OCR attempts after the FSN has been marked unresolved and its async worker slot has been released.
- The XLSX loader preflights a 50 MiB compressed-size ceiling, 4,096 entries, 250 MiB aggregate expansion, unsafe/encrypted paths, and a 1,000:1 per-entry compression ratio. These are protective policy limits, not proof that every syntactically valid workbook is benign.
- Unexpected browser context pages are scheduled for immediate closure, but event-driven containment cannot prevent Chromium from transiently allocating a popup before its close task runs. Service workers, downloads, WebSockets, and non-Flipkart/Flixcart HTTP resources remain blocked.
- Abrupt Excel publication is recovered on the next export through a durable publishing/committed journal. If that journal or a referenced previous-good backup is externally deleted or corrupted, export stops rather than guessing which generation is authoritative.
- New runs write immutable reports under `output/runs/<run_id>` and `artifacts/runs/<run_id>` plus replaceable latest-run aliases. Logs and Excel projections remain shared/latest artifacts, so archive the complete evidence set when needed.
- Commands can exit `0` even when selected FSNs are unresolved. Automation must inspect `status_counts`, the Excel `definitive` flag, and `unresolved_fsn.xlsx`.
- Per-FSN top-level counters and stage timings describe the latest attempt, while total elapsed can include earlier retries/backoff. Prior attempt snapshots are retained in `attempt_history`; use that history instead of treating top-level fields as retry-aggregated metrics.
- Retry delay is bounded exponential backoff with deterministic jitter; valid HTTP `Retry-After` delta/date values extend that delay when longer, while the whole-FSN deadline still wins.
- `Ctrl+C` preserves committed SQLite state and makes a best-effort final partial Excel projection. If that projection fails, run `export` after resolving the reported cause.
- A bounded sample is evidence for that sample and that site state only. Do not present a linear extrapolation to all 1,825 FSNs as a guaranteed runtime.
- The full 1,825-FSN workload is intentionally not part of development validation.

For internals, see [ARCHITECTURE.md](ARCHITECTURE.md). For the deployment and recovery sequence, see [docs/OPERATIONS.md](docs/OPERATIONS.md).
