# Operations and recovery

## Task Scheduler

Create `config.toml`, pass the deterministic, bounded-live, manual-review, and recovery gates, then test `scripts/daily_run.ps1` interactively before scheduling it. The script intentionally requests the complete input with both safety confirmations.

```text
Program: powershell.exe
Arguments: -NoProfile -ExecutionPolicy Bypass -File "C:\Users\ayush\Desktop\image_parse\scripts\daily_run.ps1" -Config "config.toml"
Start in: C:\Users\ayush\Desktop\image_parse
```

Run under one Windows account with read access to the input workbook and write access to `state`, `output`, `logs`, and `artifacts`. Use the repository as the Task Scheduler `Start in` directory because relative TOML paths resolve from the process working directory. The SQLite process lock refuses a concurrent writer. Headless Chromium still needs to be installed for the same Windows account and virtual environment used by the task.

## Normal daily sequence

1. Fingerprint and load the immutable input workbook.
2. Create `state/runs/<IST_TIMESTAMP>/checkpoint.db`; never seed it with prior FSN outcomes.
3. Import only compatible exact-byte OCR cache entries from the previous checkpoint.
4. Refetch current product identity/gallery evidence and every current image.
5. Run a conservative second pass for eligible unresolved technical failures.
6. Publish the dated workbook bundle, then atomically replace `output/latest`.
7. Reopen and reconcile the latest full and Yes-only files to SQLite.

Inspect `run_manifest.json`, technical run summaries/timings, structured logs, and the SQLite unresolved records before distributing the Yes-only workbook.

## Interruption

Ctrl+C preserves committed SQLite work and attempts a complete three-value projection. An abrupt process death may leave `IN_PROGRESS`; the next locked retry reclaims that stale work. Run:

```powershell
python -m flipkart_ai_assisted --config config.toml retry-unresolved
python -m flipkart_ai_assisted --config config.toml validate-output
```

With no explicit state path, `retry-unresolved` resolves the newest dated checkpoint and republishes that same timestamp. Do not explicitly retry an older checkpoint after a newer daily publication unless it has first been archived and the effect on `output/latest` has been reviewed.

## Locked or failed Excel publication

SQLite remains authoritative. Close Excel and rerun the export or retry command. Publication uses a journal and durable backups; the next publication recovers an interrupted `publishing` transaction or cleans a committed one. Never delete `.ai_assisted_export.*` files manually until recovery has been attempted and backups are archived.

## Blocks and rate limits

Do not bypass CAPTCHA, 403, 429, or other controls. Respect `Retry-After`, stop raising concurrency, and retry only when access is permitted. Identity conflicts require adapter/data investigation, not browser retry.

## Retention and backup

- Back up dated SQLite checkpoints, dated business outputs, run manifests, positive evidence, and manual validation reports. A retry can revise the files under its original dated output directory, so archive revisions when immutable history is required.
- Normal runs do not retain all product images. Positive crops default to 90-day retention; enforce the configured policy operationally.
- Bounded validation images are retained only when `debug_retain_images=true` and should be removed after review according to policy.
- Never store cookies, credentials, full browser profiles, response bodies, or secrets in source control.

## Monitoring

Alert on non-zero command exit, missing/invalid latest workbooks, falling definitive rate, increasing browser fallback/timeouts, any evidence-retention failure, anomalous zero-Yes days, and projected runtime above the office window. A zero-Yes day is possible but must be reviewed because the historical unvalidated run also produced zero Yes while containing a known resolution false-negative.
