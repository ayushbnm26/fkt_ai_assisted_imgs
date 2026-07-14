# Operations runbook

This runbook covers bounded verification, an intentionally confirmed production run, interruption/recovery, retry, export, and evidence retention on Windows. Read `README.md` first.

## Non-negotiable rules

1. SQLite is canonical. Never “repair” a result by editing Excel.
2. `No` is valid only after a complete owned gallery and successful OCR-negative processing of every distinct accepted image.
3. Do not broaden selectors to all page images, bypass access controls, solve CAPTCHAs, or route around a block.
4. Do not run the approximately 1,825-FSN input as a test. Use the 12-FSN deterministic sample.
5. Do not start two processes against the same checkpoint; the persistent `.lock.guard` file is the OS lock target and must not be deleted just because it exists.
6. Do not change the workbook or semantic configuration during a run.
7. Do not copy only `checkpoint.db` while its WAL writer is active; make a SQLite backup after stopping the process.

## 1. Prepare an operator configuration

From an activated virtual environment:

```powershell
Copy-Item config.example.toml config.local.toml
```

Review every path and limit. Add the Tesseract path if it is not discovered:

```toml
tesseract_path = 'C:\Program Files\Tesseract-OCR\tesseract.exe'
```

Keep the initial concurrency at page 4, image 8, browser 1, OCR 2 unless a prior current sample justifies less. Concurrency and most transport/browser timeouts are operational controls and may be changed deliberately between resumes; record every change and re-check block/error/timing behavior. Meaning-bearing image/gallery/ROI/threshold/allowlist settings, application/adapter versions, and the full OCR fingerprint must remain compatible. Resume restores the active scope’s stored absolute attempt ceiling even if `retry_count` changes.

Store `config.local.toml` securely if local paths are sensitive. The shipped configuration contains no cookies or credentials, and none are needed by the application.

## 2. Preflight

Verify the environment:

```powershell
python --version
python -m pip check
& "C:\Program Files\Tesseract-OCR\tesseract.exe" --version
python -m playwright install chromium
```

Inspect and fingerprint the input:

```powershell
python -m flipkart_ai_assisted --config config.local.toml inspect-input --input "flipkart test.xlsx"
```

Save the JSON output with the run evidence. Confirm:

- the expected worksheet and single `FSN` header;
- row/unique/duplicate/empty/invalid counts;
- a stable SHA-256;
- no spreadsheet editor is modifying the source.

Validate OCR:

```powershell
python -m flipkart_ai_assisted --config config.local.toml validate-ocr --positive img.webp
```

Add a representative independent negative with `--negative` when available. Do not treat the absence of such a negative as false-positive validation.

Run deterministic checks before a release or adapter change:

```powershell
python -m pytest -q -m "not live"
python -m ruff check .
python -m ruff format --check .
python -m mypy src
```

## 3. Current-site probe

Use an isolated database and directories so the non-workbook probe cannot contaminate the workbook checkpoint:

```powershell
python -m flipkart_ai_assisted --config config.local.toml probe --fsn MATEFGWNWFGUHRX2 --state-db state/probe_checkpoint.db --output-dir output/probe --log-dir logs/probe --artifact-dir artifacts/probe
```

Review:

- `output/probe/run_summary.json`;
- `output/probe/timings.csv`;
- `artifacts/probe/sample_run_report.md`;
- `logs/probe/run.jsonl` and `application.log`.

Newly completed commands also write immutable report copies under the configured `output/runs/<run_id>` and `artifacts/runs/<run_id>` trees; top-level files remain latest-run aliases.

The important gate is not whether the probe is `Yes` or `No`; it is whether exact product identity, owned gallery membership, declared counts, JSON-LD corroboration, and ordinary-image processing completed. A block, identity conflict, or unsupported layout remains unresolved.

## 4. Deterministic sample

Use a fresh workbook checkpoint for a release sample, or archive the prior one first:

```powershell
python -m flipkart_ai_assisted --config config.local.toml sample --input "flipkart test.xlsx" --sample-size 12 --seed 20260713 --state-db state/checkpoint.db --output-dir output --log-dir logs --artifact-dir artifacts
```

The command selects the first four unique FSNs plus eight seeded random FSNs. Verify the exact FSNs and input row numbers in `run_summary.json`; do not copy an old list into a new report.

Expected output model:

- selected jobs may become `YES`, `NO`, or unresolved;
- all unselected workbook jobs remain `PENDING`;
- `ai_assisted_results_partial.xlsx` preserves the entire input row order;
- unresolved cells are blank and reconciled by `unresolved_fsn.xlsx`;
- the official `ai_assisted_results.xlsx` must not be created merely for the sample.

Release-sample review:

- no failure or incomplete gallery was labeled `NO`;
- gallery provenance and rejected counts are plausible for every selected FSN;
- blocks, 429s, timeouts, and fallback use are reviewed;
- min/average/median/p95/max and stage timings are recorded;
- source hash and output order still match;
- no full image collection or browser profile was retained.

## 5. Monitor a run

Open separate PowerShell windows if desired:

```powershell
Get-Content logs\application.log -Wait
```

```powershell
Get-Content logs\run.jsonl -Wait
```

Console progress reports completed/requested, current FSN, `yes`, `no`, unresolved count, average seconds, and a simple ETA. Treat ETA as a progress hint, not a commitment.

Do not use process exit code alone as a success signal: a completed command can exit `0` with every selected FSN unresolved. Automation must parse `status_counts`, the export `definitive` flag, and unresolved workbook.

Pause the rollout and investigate if any of these increase systematically:

- `HTTP_403`, `HTTP_429`, `ANTI_BOT_PAGE`, or `CAPTCHA_DETECTED`;
- `PRODUCT_ID_MISMATCH`;
- `GALLERY_AMBIGUOUS`, `PARTIAL_GALLERY`, or `GALLERY_NOT_FOUND`;
- browser fallback frequency or browser crashes;
- image/OCR timeouts;
- per-stage p95 relative to the FSN deadline.

Do not respond to server blocking by increasing concurrency.

## 6. Clean interruption and resume

Press `Ctrl+C` once and allow contexts to close. The application prints whether its best-effort final partial Excel projection succeeded. Active tasks are recorded unresolved when cancellation reaches them; completed `YES`/`NO` jobs remain immutable.

If the interruption message reports that projection failed, refresh Excel explicitly after resolving the cause:

```powershell
python -m flipkart_ai_assisted --config config.local.toml export --state-db state/checkpoint.db --output-dir output
```

Resume the exact durable selection with the same workbook and semantic configuration:

```powershell
python -m flipkart_ai_assisted --config config.local.toml run --input "flipkart test.xlsx" --resume --state-db state/checkpoint.db --output-dir output --log-dir logs --artifact-dir artifacts
```

Check `recovered_stale_fsns`, `skipped_existing`, and attempt counts in the new summary. Definitive jobs must not repeat page/image/OCR side effects.

For an interrupted scope larger than 20, retain `--resume` and add both confirmations:

```powershell
python -m flipkart_ai_assisted --config config.local.toml run --input "flipkart test.xlsx" --resume --full-run --confirm-full-run --state-db state/checkpoint.db
```

Those flags authorize the stored large scope; they do not replace it with a newly selected run.

## 7. Abrupt termination recovery

If the process was killed or the machine restarted:

1. Prove the old process is not alive; never delete a lock for a live writer.
2. Preserve `checkpoint.db`, `checkpoint.db-wal`, `checkpoint.db-shm`, `.lock`, and `.lock.guard` together before manual intervention. The guard file normally persists; its OS byte-range lock—not its existence—indicates live ownership.
3. Rerun the same resume command. A valid same-host lock whose PID is dead is recovered automatically.
4. An `IN_PROGRESS` job becomes stale only after `fsn_deadline_seconds + cleanup_grace_seconds` (48 seconds with defaults). Before that threshold, it remains unresolved rather than being double-claimed.
5. If the lock is malformed or belongs to another host, stop and investigate ownership. Do not blindly remove it.

Automated recovery tests manipulate timestamps rather than killing a production process; see `docs/VALIDATION.md`.

## 8. Retry unresolved work

Retry only policy-eligible `RETRYABLE_ERROR` and `PARTIAL` jobs:

```powershell
python -m flipkart_ai_assisted --config config.local.toml retry-failed --state-db state/checkpoint.db --output-dir output --log-dir logs --artifact-dir artifacts
```

The command preserves attempt history and adds the configured retry allowance. It does not select `BLOCKED` or `TERMINAL_ERROR`. Investigate those errors instead:

- identity mismatch: verify the requested FSN and current page metadata;
- unsupported/ambiguous gallery: collect sanitized evidence, update fixtures/adapter, increment the adapter version, and begin with a compatible fresh checkpoint;
- invalid input/content: correct the upstream source in a new, separately fingerprinted run rather than mutating a bound workbook;
- anti-bot/CAPTCHA: wait or stop; do not bypass.

If an eligible production retry scope exceeds 20, provide both confirmations directly:

```powershell
python -m flipkart_ai_assisted --config config.local.toml retry-failed --state-db state/checkpoint.db --full-run --confirm-full-run
```

The same authorization can be stored in a reviewed TOML file containing both:

```toml
full_run = true
confirm_full_run = true
```

This is production authorization, not a workaround for the safety guard.

## 9. Excel export and locked destinations

Export is always reconstructible from SQLite:

```powershell
python -m flipkart_ai_assisted --config config.local.toml export --state-db state/checkpoint.db --output-dir output
```

Each temporary workbook is closed, flushed, reopened, validated, and atomically replaced. Existing public outputs remain visible while durable backups and a publication journal are prepared. A caught failure restores the exact prior output set; after an abrupt process death, the next export uses the journal to roll back an incomplete publication or retain a committed generation. If Microsoft Excel holds a destination open:

1. leave the state database untouched;
2. close the workbook in Excel;
3. remove no temporary file until confirming no process is exporting;
4. rerun the export command;
5. reopen the result and unresolved workbook programmatically or with the validation procedure.

An export error must not cause a `YES`/`NO` change. The previous valid destination is the last known-good projection.

## 10. Checkpoint backup

Stop the processing command and confirm its metadata `.lock` is gone. Do not delete the persistent `.lock.guard`; its unlocked existence is normal. Use SQLite’s online backup API rather than copying only the main database while WAL may contain committed pages:

```powershell
New-Item -ItemType Directory -Force artifacts\backups | Out-Null
python -c "import sqlite3; s=sqlite3.connect(r'state/checkpoint.db'); d=sqlite3.connect(r'artifacts/backups/checkpoint-pre-full.db'); s.backup(d); d.close(); s.close()"
```

Test that the backup opens before relying on it:

```powershell
python -c "import sqlite3; c=sqlite3.connect(r'artifacts/backups/checkpoint-pre-full.db'); print(c.execute('PRAGMA integrity_check').fetchone()[0]); c.close()"
```

Archive the input audit, exact configuration, source SHA-256, test summary, probe/sample reports, and logs with the database backup. Do not archive cookies, browser profiles, `.venv`, caches, or downloaded image collections.

## 11. Full-run authorization

The full input must not be executed during development. Before an intentional production run, require written/operator signoff for all of these:

- deterministic tests/lint/type check pass in the final tree;
- current live probe and deterministic sample are reviewed;
- unresolved sample cases and OCR validation risk are accepted;
- current site evidence still matches the adapter contract;
- source hash/configuration are frozen;
- output is closed in Excel;
- checkpoint backup and disk space are verified;
- monitoring and interruption ownership are assigned;
- server response permits conservative access.

Only then run:

```powershell
python -m flipkart_ai_assisted --config config.local.toml run --input "flipkart test.xlsx" --full-run --confirm-full-run --state-db state/checkpoint.db --output-dir output --log-dir logs --artifact-dir artifacts
```

Using the sample checkpoint allows already definitive sample FSNs to be skipped when configuration/adapter/OCR fingerprints match. Existing blocked/terminal jobs remain unresolved and may prevent an official workbook.

The dual flags authorize scale; they do not weaken identity, gallery, timeout, access, or output checks.

## 12. Completion checks

At command end:

1. record status counts and exact elapsed/timing statistics from `run_summary.json`;
2. reconcile every unresolved source row;
3. verify no stale writer/lock remains;
4. run `export` once more if needed;
5. reopen and validate Excel headers, row count, source order, and values;
6. compare source SHA-256 with preflight;
7. run SQLite `PRAGMA integrity_check` on a backup;
8. archive reports/logs/config/source audit and checkpoint backup;
9. state explicitly whether the official workbook exists or the result remains partial.

Official completion exists only when `export` reports `definitive: true`, zero unresolved rows, and a validated `output/ai_assisted_results.xlsx`.

## Incident guide

| Symptom | Safe response |
|---|---|
| Tesseract missing/version changed | Stop; restore explicit path/version or begin a deliberately new OCR-fingerprint run. |
| Chromium missing | Install with the active environment’s `python -m playwright install chromium`; rerun bounded validation. |
| Checkpoint/config mismatch | Restore exact source/config or use a new state path; never coerce the old manifest. |
| Live checkpoint lock | Stop the second command. Identify the owner. |
| Dead valid same-host lock | Let the next command recover it automatically. |
| 403/429/CAPTCHA/block | Lower/stop traffic and preserve unresolved state; do not bypass. |
| Identity mismatch | Manual product-page review; never scrape the redirect/alternate product as requested. |
| Gallery unsupported/ambiguous | Update the versioned adapter with fixtures and tests; never use all page images. |
| Image too large/invalid | Keep the FSN unresolved; do not disable resource bounds globally. |
| OCR timeout/failure | Keep unresolved; verify engine/path/resources and retry within policy. |
| Excel locked/export failed | Close Excel and rerun `export`; SQLite remains canonical. |
| Database integrity failure | Stop writes, preserve DB/WAL/SHM, restore verified backup, and investigate before resuming. |
