# Validation and evidence procedure

This document defines how to produce release evidence. It intentionally contains no hard-coded live statuses, selected FSNs, pass counts, or timings: those values must come from the final command run and generated artifacts.

The full approximately 1,825-FSN input is prohibited in this procedure. The live budget is one explicit probe plus one deterministic 12-FSN sample.

## Evidence directory

Create the directories before capturing command output:

```powershell
New-Item -ItemType Directory -Force artifacts, output, logs, state | Out-Null
```

Record environment versions:

```powershell
python --version 2>&1 | Tee-Object artifacts\environment.txt
python -m pip --version 2>&1 | Tee-Object -Append artifacts\environment.txt
python -m pip freeze 2>&1 | Tee-Object -Append artifacts\environment.txt
& "C:\Program Files\Tesseract-OCR\tesseract.exe" --version 2>&1 | Tee-Object -Append artifacts\environment.txt
```

Do not include environment variables, cookies, browser profiles, or authentication material.

## 1. Source immutability and input audit

Capture the source digest before any test:

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath "flipkart test.xlsx" | Format-List | Out-File -Encoding utf8 artifacts\source_hash_before.txt
```

Capture the application audit:

```powershell
python -m flipkart_ai_assisted inspect-input --input "flipkart test.xlsx" 2>&1 | Tee-Object artifacts\input_inspection.json
```

Review the JSON for the selected sheet, exact headers, row count, unique count, duplicates, empties, invalids, whitespace, first rows, and SHA-256. The input loader also hashes before and after parsing, so a concurrent edit fails instead of producing mixed evidence.

At the end of validation, capture the digest again:

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath "flipkart test.xlsx" | Format-List | Out-File -Encoding utf8 artifacts\source_hash_after.txt
Compare-Object (Get-Content artifacts\source_hash_before.txt) (Get-Content artifacts\source_hash_after.txt)
```

`Compare-Object` must emit nothing. If it emits a difference, invalidate the checkpoint/output evidence and investigate.

## 2. OCR validation

Run the supplied positive through the real installed Tesseract:

```powershell
python -m flipkart_ai_assisted validate-ocr --positive img.webp --tesseract "C:\Program Files\Tesseract-OCR\tesseract.exe" 2>&1 | Tee-Object artifacts\ocr_validation.json
```

Repeat with an independently curated negative if one exists:

```powershell
python -m flipkart_ai_assisted validate-ocr --positive img.webp --negative "C:\validation\known-negative.jpg" 2>&1 | Tee-Object artifacts\ocr_validation_with_negative.json
```

Validation gates:

- the known positive is detected with retained raw/normalized text, score, ROI, preprocessing, and engine fingerprint;
- `assisted` without an AI-like anchor remains negative in deterministic tests;
- a borderline base pass is not accepted without a separate higher-scale confirmation meeting the full threshold;
- OCR timeout/decode/engine failures raise unresolved errors rather than negative results;
- lack of an independent negative is reported as a limitation, not hidden.

## 3. Deterministic suite, lint, and types

Capture every final command after all source/documentation edits. Preserve the process exit code; do not report success based only on a partial console scrollback.

```powershell
python -m pytest -q -m "not live" 2>&1 | Tee-Object artifacts\test_summary.txt
if ($LASTEXITCODE -ne 0) { throw "Non-live tests failed" }
python -m ruff check . 2>&1 | Tee-Object -Append artifacts\test_summary.txt
if ($LASTEXITCODE -ne 0) { throw "Ruff check failed" }
python -m ruff format --check . 2>&1 | Tee-Object -Append artifacts\test_summary.txt
if ($LASTEXITCODE -ne 0) { throw "Ruff format check failed" }
python -m mypy src 2>&1 | Tee-Object -Append artifacts\test_summary.txt
if ($LASTEXITCODE -ne 0) { throw "Mypy failed" }
```

The test report must include exact passed/failed/skipped counts and duration. Any skip needs a reason. Minimum evidence areas are:

- input preservation and fingerprint changes;
- identity match/conflict/missing/block and redirect safety;
- owned gallery order/completeness and distractor exclusion;
- browser raw/rendered/scoped-network evidence, lazy startup, strict fallback refusal, and cleanup;
- image URL/redirect/DNS/MIME/magic/size/pixel/decode safety;
- OCR normalization/anchor/ROI/variant/threshold/confirmation/timeout/fingerprint;
- positive early stop and exhaustive negative;
- injected download, decode, OCR, partial-gallery, and deadline failures never becoming `NO`;
- transaction rollback, stale recovery, immutable definitive state, exact cache keys;
- official/partial Excel contracts, order, validation failure, and locked replacement.

The opt-in browser test accesses the current site and must be recorded separately:

```powershell
$env:RUN_LIVE_FLIPKART_TESTS = "1"
python -m pytest -q -m live 2>&1 | Tee-Object artifacts\live_test_summary.txt
Remove-Item Env:RUN_LIVE_FLIPKART_TESTS
```

A live skip or block is not a deterministic-suite failure, but it must be disclosed in the handoff.

## 4. One-FSN live probe

Use a clean, isolated scope:

```powershell
Remove-Item state\probe_checkpoint.db* -ErrorAction SilentlyContinue
python -m flipkart_ai_assisted probe --fsn MATEFGWNWFGUHRX2 --state-db state/probe_checkpoint.db --output-dir output/probe --log-dir logs/probe --artifact-dir artifacts/probe 2>&1 | Tee-Object artifacts\probe_command_output.txt
```

The cleanup command is appropriate only for a disposable probe database and only when no probe process is running. Never apply it to the canonical workbook checkpoint.

Record from generated artifacts:

- requested and verified active FSN;
- live-access success/failure and HTTP/block classification;
- extraction strategy and ownership evidence;
- accepted/rejected media counts and reasons;
- image/OCR/cache/early-stop counters;
- final durable status and error code, if unresolved;
- elapsed and stage timings.

Also determine whether the example FSN occurs in the workbook. If it does not, label it `supplementary_probe`; do not insert it into the workbook output.

## 5. Fresh deterministic sample

Only remove prior sample files when they have been archived and no process owns them. A safe release rehearsal normally uses a new state filename rather than deleting history. The canonical command is:

```powershell
python -m flipkart_ai_assisted sample --input "flipkart test.xlsx" --sample-size 12 --seed 20260713 --state-db state/checkpoint.db --output-dir output --log-dir logs --artifact-dir artifacts 2>&1 | Tee-Object artifacts\sample_command_output.txt
```

Required evidence:

- seed `20260713`;
- all 12 exact FSNs and input row numbers from `selection`;
- first-four versus seeded membership (preserve the recorded `source`/row evidence);
- exact status counts and each FSN’s status/error;
- images discovered, accepted, rejected, downloaded, OCR processed, cache hits, early stop, browser fallback, and strategy;
- total wall time and per-FSN min/average/median/p95/max;
- per-stage timings from `timings.csv`;
- source workbook hash before and after;
- explicit statement that no full run occurred.

Do not substitute expected values or values from an earlier run. `output/run_summary.json` is the authoritative report for the latest command.

## 6. SQLite audit

Open the checkpoint read-only after the writer has stopped:

```powershell
python -c "import sqlite3; c=sqlite3.connect('file:state/checkpoint.db?mode=ro', uri=True); print('integrity', c.execute('PRAGMA integrity_check').fetchone()[0]); print('statuses', c.execute('SELECT status, COUNT(*) FROM jobs GROUP BY status ORDER BY status').fetchall()); print('attempts', c.execute('SELECT COUNT(*) FROM job_attempts').fetchone()[0]); print('images', c.execute('SELECT COUNT(*) FROM image_state').fetchone()[0]); print('cache', c.execute('SELECT COUNT(*) FROM ocr_cache').fetchone()[0]); c.close()" 2>&1 | Tee-Object artifacts\checkpoint_audit.txt
```

Inspect manifest/version binding without dumping raw page or image evidence:

```powershell
python -c "import sqlite3; c=sqlite3.connect('file:state/checkpoint.db?mode=ro', uri=True); c.row_factory=sqlite3.Row; r=c.execute('SELECT workbook_sha256, sheet_name, normalized_count, duplicate_count, empty_count, invalid_count, application_version, ocr_version, extraction_adapter_version FROM input_manifest WHERE id=1').fetchone(); print(dict(r)); c.close()" 2>&1 | Tee-Object -Append artifacts\checkpoint_audit.txt
```

Gates:

- `integrity` is `ok`;
- one manifest matches the input audit;
- definitive states are never duplicated/reversed;
- no `IN_PROGRESS` row remains after a clean completed command;
- attempts and image states reconcile with selected reports;
- no secret or full binary body is present in logs/artifacts.

## 7. Workbook validation

The application reopens and validates each workbook before exposing its final name. Independently inspect the sample projection and compare it with the source:

```powershell
@'
from pathlib import Path
from openpyxl import load_workbook

source = load_workbook("flipkart test.xlsx", read_only=True, data_only=False, keep_links=False)
result_path = Path("output/ai_assisted_results_partial.xlsx")
result = load_workbook(result_path, read_only=True, data_only=False, keep_links=False)
try:
    assert result.sheetnames == ["Results"]
    ws = result["Results"]
    assert tuple(cell.value for cell in next(ws.iter_rows(min_row=1, max_row=1))) == (
        "FSN", "AI Assisted Image Present?"
    )
    result_rows = list(ws.iter_rows(min_row=2, values_only=True))
    source_ws = source[source.sheetnames[0]]
    source_rows = [row[0] for row in source_ws.iter_rows(min_row=2, min_col=1, max_col=1, values_only=True)]
    assert len(result_rows) == len(source_rows)
    assert [row[0] for row in result_rows] == source_rows
    assert all(row[1] in (None, "Yes", "No") for row in result_rows)
    print({"path": str(result_path), "rows": len(result_rows), "validated": True})
finally:
    result.close()
    source.close()
'@ | python - 2>&1 | Tee-Object artifacts\workbook_validation.txt
```

For a final definitive projection, substitute `output/ai_assisted_results.xlsx` and additionally require every result cell to be `Yes` or `No`. The official workbook must have no diagnostic columns. Validate `unresolved_fsn.xlsx` separately and reconcile its row count with blank partial result cells.

## 8. Forced transaction/recovery tests

Run targeted deterministic recovery coverage:

```powershell
python -m pytest -q tests\test_state_store.py tests\test_pipeline.py tests\test_exporter.py -k "stale or rollback or rerun or locked or preserves_previous or second_pair" 2>&1 | Tee-Object artifacts\recovery_test_summary.txt
```

The tests must demonstrate:

- an exception inside completion rolls back the entire FSN transaction;
- a stale `IN_PROGRESS` row becomes retryable and receives a new attempt number;
- a committed definitive result survives database close/reopen and is skipped on rerun;
- an output validation exception leaves the previous workbook bytes unchanged;
- a simulated Windows locked replacement leaves SQLite and the prior workbook intact.

## 9. Bounded interruption/resume rehearsal

Use a dedicated state/output scope; never use the complete dataset as a crash test.

Start the 12-FSN sample:

```powershell
python -m flipkart_ai_assisted sample --input "flipkart test.xlsx" --sample-size 12 --seed 20260713 --state-db state/recovery_checkpoint.db --output-dir output/recovery --log-dir logs/recovery --artifact-dir artifacts/recovery
```

After at least one `progress` line confirms a committed FSN, press `Ctrl+C` once. Record the interruption output. Then resume:

```powershell
python -m flipkart_ai_assisted run --input "flipkart test.xlsx" --resume --state-db state/recovery_checkpoint.db --output-dir output/recovery --log-dir logs/recovery --artifact-dir artifacts/recovery 2>&1 | Tee-Object artifacts\recovery_resume_output.txt
```

Validate:

- already definitive FSNs report `skipped_existing` and their attempt/evidence is not duplicated;
- interrupted `PARTIAL` work is retried only within policy;
- any stale row is listed under `recovered_stale_fsns` after the stale threshold;
- final results and attempts match SQLite;
- the stored absolute attempt ceiling is retained across resume;
- workbook row count/order remain exactly the source order;
- no interrupted/failing FSN became `No` merely due to cancellation.

If the sample completes before manual interruption, do not fabricate a recovery result. Rely on deterministic injected recovery evidence or rerun with the same bounded scope under controlled conditions.

## 10. Locked-output rehearsal

The automated exporter test is deterministic evidence. A Windows integration rehearsal can additionally be performed on the disposable `output/recovery` workbook:

1. Produce and archive a known-good partial workbook.
2. Open that workbook in Microsoft Excel so Windows holds it.
3. Run:

   ```powershell
   python -m flipkart_ai_assisted export --state-db state/recovery_checkpoint.db --output-dir output/recovery
   ```

4. Record the non-zero/export error, confirm the prior workbook still opens and its hash is unchanged, and confirm SQLite status counts are unchanged.
5. Close Excel and rerun `export`; it must validate and replace successfully.

Never intentionally lock the only unarchived production output during an active run.

## 11. Performance report

Use actual sample fields from `run_summary.json` and `timings.csv`. Report:

- total wall time;
- per-FSN minimum, average, median, p95, maximum;
- page fetch, identity, gallery, browser fallback, image download, decode, OCR, and attempt-total timings;
- images per FSN, early-stop rate, cache hits, retry counts, and fallback frequency;
- block/rate-limit/error incidence at current concurrency.

State whether timings include skipped checkpoint results. Per-stage top-level counters/timings represent the latest attempt, while total FSN elapsed may include prior retries and backoff; label that distinction and use `attempt_history` for prior snapshots rather than adding fields as if they were already retry-aggregated. Do not multiply the sample average by 1,825 and present the result as a guarantee; gallery sizes, caching, network latency, fallback, blocking, and unresolved retry behavior are not linear constants.

## 12. Final evidence checklist

- [ ] `artifacts/environment.txt`
- [ ] `artifacts/input_inspection.json`
- [ ] matching `source_hash_before.txt` and `source_hash_after.txt`
- [ ] `artifacts/ocr_validation.json` and negative-validation limitation/result
- [ ] exact deterministic pass/skip/fail counts in `artifacts/test_summary.txt`
- [ ] live test result in `artifacts/live_test_summary.txt`
- [ ] isolated probe state and probe reports
- [ ] sample `state/checkpoint.db`
- [ ] `output/run_summary.json`
- [ ] `output/timings.csv`
- [ ] `artifacts/sample_run_report.md`
- [ ] immutable `output/runs/<run_id>/` and `artifacts/runs/<run_id>/` report copies for newly generated runs
- [ ] `output/ai_assisted_results_partial.xlsx`
- [ ] `output/unresolved_fsn.xlsx`
- [ ] `artifacts/checkpoint_audit.txt`
- [ ] `artifacts/workbook_validation.txt`
- [ ] recovery and locked-export evidence
- [ ] exact tested FSNs and row numbers
- [ ] exact live statuses/errors and timing statistics
- [ ] explicit confirmation that all 1,825 FSNs were not run

If a command fails, retain its output and report the blocker. Never replace a missing result with an assertion that it “should” pass.
