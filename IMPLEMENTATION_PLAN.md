# Implementation and validation plan

This plan is the change-control checklist for the detector. It separates implemented code from evidence that must be regenerated against the current environment and live site. Generated reports—not this plan—are authoritative for pass counts, exact FSNs, statuses, and timings.

Status as documented on 2026-07-13:

- Core modules, fixtures, tests, configuration, CLI, and documentation are present.
- Deterministic and live validation must be rerun after the final source edit and captured in artifacts.
- The complete approximately 1,825-FSN run is explicitly out of scope for development validation.

## Phase 1: inspect supplied evidence

Deliverables and gates:

- [x] Inventory the workspace without modifying the source workbook, notebook, or supplied image.
- [x] Read `calc.ipynb` and preserve its ROI/preprocessing behavior as the OCR baseline.
- [x] Inspect workbook sheets, the `FSN` header, row types, normalization, duplicates, empties, and source SHA-256.
- [x] Inspect Python/package/browser/Tesseract availability.
- [x] Probe the current product endpoint manually to identify active-product and gallery evidence before implementing selectors.
- [x] Record final input audit and current live evidence in README/generated artifacts using actual command output.
- [x] Recheck the source workbook hash after bounded validation.

Exit criterion: the data contract and current site evidence are known, and none of the supplied files has been rewritten.

## Phase 2: architecture

- [x] Separate input, scheduling, page retrieval, identity, gallery, browser evidence, image safety, OCR, state, export, reports, logs, and CLI.
- [x] Define an asymmetric decision contract: early `YES`, exhaustive `NO`, all incomplete work unresolved.
- [x] Define the durable state machine and immutable definitive results.
- [x] Define request-first extraction and a bounded browser evidence fallback.
- [x] Define exact product/gallery ownership and completeness proof.
- [x] Define bounded queue, independent concurrency limits, nested timeouts, and a whole-FSN deadline.
- [x] Define SQLite as canonical and Excel as a validated atomic projection.
- [x] Define untrusted-content, redirect, DNS, MIME, byte, pixel, and formula-injection boundaries.

Exit criterion: `ARCHITECTURE.md` names every trust and state transition relevant to `YES`/`NO`.

## Phase 3: implementation

### Input and configuration

- [x] Typed `AppConfig` with validated defaults and TOML/CLI overrides.
- [x] Bounded XLSX ZIP preflight, read-only input, exact source-row preservation, normalized unique processing IDs, and before/after SHA-256.
- [x] Input/config/version binding in SQLite; refuse incompatible resume.
- [x] Deterministic first-four plus seeded-random sample selection.
- [x] Hard 20-FSN development limit and dual full-run confirmation.

### Product and gallery evidence

- [x] Reusable pooled HTTP client with explicit redirects, host validation, MIME/size bounds, and typed failures.
- [x] Content-level product identity requirement and conflict rejection.
- [x] JSON-only initial-state parsing; no JavaScript evaluation.
- [x] Unique active-FSN multimedia widget, exact per-item owner, contiguous order, explicit video exclusion, declared-count and Product JSON-LD corroboration.
- [x] No page-wide `img` fallback.
- [x] Reusable Playwright capture of raw HTML, rendered DOM, and scoped JSON with page cleanup.
- [x] Network fallback requires the full multimedia-widget/count/JSON-LD proof; rendered DOM is diagnostic-only under the current adapter.

### Image and OCR

- [x] Exact HTTPS CDN allowlist, DNS public-address check, revalidated redirects, MIME/magic validation, raster/animation/dimension/byte/pixel bounds.
- [x] In-memory images, URL deduplication, exact-byte SHA-256 deduplication, and configuration-keyed OCR cache.
- [x] Notebook-derived ratio crops, grayscale/CLAHE/Otsu variants, and bounded Tesseract calls.
- [x] Phrase-anchor requirement; `assisted` alone cannot become positive.
- [x] Moderate resolution first; separate higher-scale confirmation for borderline evidence and a 1500px fetch only for a still-negative borderline pipeline result.
- [x] First confirmed positive stops later gallery work.

### Durability, observability, and output

- [x] SQLite WAL, `synchronous=FULL`, transactions, attempts, heartbeats, image state, and stale recovery.
- [x] Process lock with conservative same-host dead-PID cleanup.
- [x] Bounded worker queue, independent page/image/browser/OCR concurrency, deterministic jittered retries, and whole-FSN deadline.
- [x] Structured JSONL and text logs, progress counters, identity/gallery/attempt metrics, immutable per-run JSON/CSV/Markdown reports, and latest aliases.
- [x] Official/partial/unresolved workbook split, source order, exact headers, literal text, reopen validation, `fsync`, and `os.replace`.

Implementation follow-ups that must not be overstated:

- [x] Parse valid HTTP `Retry-After` delta/date values and prove pipeline delay selection with deterministic tests.
- [x] Lazy-start Playwright only when request-first gallery proof triggers browser fallback.
- [x] Attempt a final partial Excel projection on graceful interruption without masking `Ctrl+C`; canonical state remains the fallback.
- [x] Keep input inspection and network FSN minimum-length validation aligned.
- [ ] If strict post-cancellation worker termination is required, move raster decode/OCR drivers to killable worker processes; `asyncio.to_thread` can only bound the caller wait.
- [x] Add a durable export publication journal/recovery pass with non-destructive previous-good backups and orphan cleanup.
- [ ] Pin validated DNS destinations or require a public-only outbound boundary; hostname preflight followed by client re-resolution is not connection pinning.
- [ ] Add browser response streaming/process memory containment; response bodies lacking a trustworthy length are currently capped only after materialization.
- [x] Immediately close unexpected browser context pages and prove the owned page remains open.
- [x] Add an explicit deadline to Tesseract version discovery.
- [ ] Decide whether unresolved selections should produce a distinct CLI exit code.

## Phase 4: deterministic validation

Run from a clean activated environment:

```powershell
python -m pytest -q -m "not live"
python -m ruff check .
python -m ruff format --check .
python -m mypy src
```

Required test groups:

- [x] Input ZIP safety/header/types/whitespace/duplicates/malformed file/source-change behavior.
- [x] Product identity matches, conflicts, missing evidence, redirects, blocks, and HTTP failures.
- [x] Gallery ownership, counts, ordering, distractors, variants, reviews, recommendations, videos, strict network fallback, and unsafe DOM/generic-Product refusal.
- [x] Image URL/DNS/redirect/MIME/magic/size/pixel/animation/decode boundaries.
- [x] OCR normalization, anchor, ROI order, thresholds, separate borderline confirmation, timeout/failure, fingerprint, and real supplied positive.
- [x] `YES` early stop and exhaustive `NO`; injected download/decode/OCR/gallery/deadline failures cannot become `NO`.
- [x] WAL durability, immutable results, rollback, stale recovery, attempt history, image state, and exact cache keys.
- [x] Official and partial Excel contracts, output order, validation failure, locked replacement, and previous-output preservation.
- [x] Browser resource reuse, concurrency bound, raw/rendered distinction, scoped JSON, timeout, redirect, size, and cleanup.
- [ ] Capture the final exact pass/skip/fail counts and wall time in `artifacts/test_summary.txt` after all edits.

Exit criterion: all non-live tests, lint, format check, and type check pass in the final tree; any skip is explained.

## Phase 5: bounded live validation

Use isolated probe state, then the deterministic workbook sample:

```powershell
python -m flipkart_ai_assisted probe --fsn MATEFGWNWFGUHRX2 --state-db state/probe_checkpoint.db --output-dir output/probe --log-dir logs/probe --artifact-dir artifacts/probe
python -m flipkart_ai_assisted sample --input "flipkart test.xlsx" --sample-size 12 --seed 20260713 --state-db state/checkpoint.db --output-dir output --log-dir logs --artifact-dir artifacts
```

Evidence gates:

- [x] Record that the example FSN is workbook row 888 but was processed in an isolated probe scope outside the 12-FSN selection.
- [x] Record exact selected FSNs and row numbers from `run_summary.json`.
- [x] Record per-FSN status, gallery strategy, images discovered/accepted/rejected/downloaded/OCRed, cache hits, errors, and elapsed seconds.
- [x] Verify accepted media provenance and explicit YouTube exclusion for the probe/current adapter.
- [x] Verify no live failure became `NO`.
- [x] Verify partial workbook and unresolved report preserve all 1,825 source rows and order.
- [x] Record actual minimum/average/median/p95/maximum and stage timings without promising full-run duration.
- [x] Process only the 12 sample FSNs plus one isolated explicit probe.

Exit criterion: live access and bounded sample results are reported exactly, including unresolved work. A site block is a valid unresolved outcome, not a reason to weaken controls.

## Phase 6: break and recover

Automated failure injection is mandatory; a bounded operator rehearsal is recommended before production.

- [x] Inject an exception inside a completion transaction and prove the whole FSN write rolls back.
- [x] Reclaim a stale `IN_PROGRESS` attempt and retry it under a new attempt number.
- [x] Rerun a definitive job and prove network/OCR side effects are skipped.
- [x] Inject output validation failure and prove the last good workbook survives.
- [x] Inject locked-destination replacement failure and prove SQLite/previous output survive.
- [ ] Interrupt a fresh bounded sample only after at least one progress commit, then resume the same durable scope.
- [ ] Record which definitive FSNs were skipped, which partial/stale FSNs were retried, final attempt counts, and output order.
- [ ] Run `export` after the interruption and validate both workbooks.

The exact procedure is in `docs/VALIDATION.md`. Never use the full workbook as a recovery test.

## Phase 7: final validation

- [ ] Reopen `state/checkpoint.db` and record state counts, attempts, no stale live writer, manifest hash, versions, and active scope.
- [x] Reopen the sample results workbook and verify one `Results` sheet, exact two headers, 1,825 rows, original order, and only `Yes`/`No`/blank as appropriate.
- [x] Reopen `unresolved_fsn.xlsx` and reconcile the 1,823 blank sample results.
- [ ] Validate `run_summary.json`, `timings.csv`, `run.jsonl`, and the Markdown report are readable and agree on the run ID/selection.
- [ ] Compare source workbook SHA-256 to the initial audit.
- [ ] Confirm no downloaded image collection, browser profile, cookies, secrets, or generated cache was added to deliverables.
- [x] Confirm `output/ai_assisted_results.xlsx` is absent because 1,823 source rows remain unresolved.
- [x] Confirm no all-1,825 run occurred.

Exit criterion: each delivered claim points to a concrete artifact or command output.

## Phase 8: operational handoff

- [x] Installation and Tesseract/Playwright setup in `README.md`.
- [x] Exact inspect, OCR, probe, sample, limit, resume, retry, export, and dual-confirmed full-run commands.
- [x] Configuration/default reference and semantic resume warning.
- [x] Architecture, state machine, trust boundaries, concurrency, checkpoint, output, error, security, and adapter change control.
- [x] Deployment, monitoring, interruption, retry, export-lock, and backup runbook.
- [x] Known limitations and troubleshooting.
- [ ] Fill the final engineering response with actual pass counts, exact tested FSNs, timings, live-access result, unresolved statuses, hash, and artifact paths.

## Release decision

A full run is not authorized merely because the software installs or deterministic tests pass. The operator should proceed beyond a bounded sample only if:

1. current live extraction proves exact identity, gallery ownership, completeness, and distractor exclusion;
2. supplied and independently curated OCR validation is acceptable for the intended risk;
3. no systematic block/rate-limit pattern is present;
4. unresolved sample cases are understood;
5. crash/resume and locked-export checks pass;
6. checkpoint/output backups and monitoring are in place;
7. both full-run confirmation flags are provided intentionally.

If any gate fails, preserve artifacts and state, repair the bounded case, and repeat validation. Never “complete” unresolved rows as `No`.
