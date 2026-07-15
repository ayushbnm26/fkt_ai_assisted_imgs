# Implementation and validation plan

This is a change-control checklist, not an acceptance report. Generated command output and reviewed artifacts are authoritative for pass counts, FSNs, statuses, disagreements, and timings. As of 2026-07-15, the implementation is substantially hardened, but the post-edit deterministic run and production evidence gates must still be completed and recorded.

## Phase 1 - repository and evidence audit

- [x] Inventory source, tests, input workbook, notebook, supplied positive, checkpoints, logs, reports, and prior outputs without modifying supplied inputs.
- [x] Establish the input row/FSN count and SHA-256 from `inspect-input`.
- [x] Run the pre-change deterministic suite and supplied OCR validation.
- [x] Treat historical live/full-run statuses as diagnostic evidence only; they do not prove current OCR accuracy or gallery correctness.
- [x] Identify the known moderate-resolution false-negative and unresolved extraction/access causes.

Exit criterion: root causes and safety invariants are written in `AGENTS.md` and `ARCHITECTURE.md`.

## Phase 2 - extraction, detector, and freshness implementation

- [x] Keep input, HTTP identity, gallery extraction, browser evidence, image safety, OCR, evidence retention, pipeline, state, export, reports, and CLI independently testable.
- [x] Require authoritative active-FSN identity and fail on any authoritative conflict.
- [x] Prove gallery ownership/completeness without page-wide image scraping; exclude videos, reviews, recommendations, variants, logos, banners, and decoration.
- [x] Accept corroborated canonical asset sets/subsets where CDN/order variants are harmless, while rejecting any outside asset or incomplete/ambiguous structure.
- [x] Add bounded browser evidence for eligible timeout/5xx, missing-identity, and extraction failures without bypassing CAPTCHA, 403, 429, or identity conflicts.
- [x] Harden image redirect/DNS/MIME/magic/size/pixel/decode checks and legitimate Flixcart host handling.
- [x] Require an anchored AI-like plus assisted-like phrase across measured split/merged/confused OCR forms.
- [x] Make moderate negative OCR a screen only; require current high-resolution bytes and a bounded high-resolution decision before `No`.
- [x] Version the detector with Tesseract executable/version/traineddata and dependency/runtime provenance.
- [x] Retain atomic positive crops/provenance and create opt-in review images with blank visual labels.
- [x] Create a fresh dated checkpoint for every daily run; import only exact-byte OCR cache rows, never yesterday's FSN results, galleries, attempts, or image state.
- [x] Add a controlled, code-allowlisted second pass with fresh clients, reduced concurrency, and longer bounded timeouts.
- [x] Publish the exact three-value full workbook, Yes-only workbook, daily comparison workbooks, and manifest under dated/latest paths.

Exit criterion: all false-`No`, gallery-leakage, and stale-decision paths have deterministic regression coverage or fail safely as `Can't Confirm`.

## Phase 3 - final deterministic gate

Run after every final source edit:

```powershell
python -m flipkart_ai_assisted validate-ocr
python -m pytest -q -m "not live"
python -m ruff check .
python -m mypy src
```

- [ ] Record exact pass/fail/skip counts and durations in `artifacts/test_summary.txt`.
- [ ] Confirm the supplied positive passes.
- [ ] Confirm `validate-ocr` gates the 832-pixel miss/high-resolution recovery and the detector/pipeline regressions also pass.
- [ ] Confirm workbook validation, previous-good rollback, exact-byte cache invalidation/import, stale recovery, and single-writer tests pass.
- [ ] Run `git diff --check` and confirm generated outputs or secrets were not accidentally added.

Exit criterion: every command succeeds in the final tree; skips and warnings are explained.

## Phase 4 - bounded current-site validation

Follow `docs/VALIDATION.md` using isolated paths and `development_limit=60`:

- [ ] Probe the named historical problem FSNs sequentially and record current identity/gallery evidence.
- [ ] Complete a fresh 10-15 FSN `daily-run` smoke snapshot.
- [ ] Validate its latest full and Yes-only workbooks against its dated checkpoint.
- [ ] If access and extraction are healthy, complete a seeded 40-60 FSN `sample` run.
- [ ] Record exact Yes/No/Can't Confirm counts, codes/stages, accepted/rejected media, browser/cache/high-resolution rates, and source hash.
- [ ] Stop rather than increase pressure when CAPTCHA, 403, 429, or systematic blocking appears.

Exit criterion: current site access and supported gallery structures are demonstrated on the bounded scopes, with no failure converted to `No`.

## Phase 5 - blind visual review and accuracy gate

- [ ] Review every accepted image for all predicted `Yes`, every `Can't Confirm`, at least 15 random `No` FSNs, and every regression probe.
- [ ] Have an independent reviewer label images without first seeing predictions when possible.
- [ ] Reconcile visual labels, program predictions, gallery membership, hashes, and evidence crops in `manual_validation.csv` and `manual_validation_report.md`.
- [ ] Fix and add a regression for every explained discrepancy; rerun the affected bounded set.
- [ ] Report unresolved/uncertain labels rather than inventing ground truth.

Targets: at least 95% definitive (98% stretch), zero known reviewed false negatives, zero unexplained reviewed false positives, and retained evidence for every `Yes`.

Exit criterion: no unexplained reviewed discrepancy remains. If visual review is incomplete, production acceptance is explicitly pending.

## Phase 6 - recovery and publication rehearsal

Automated failure injection is necessary but does not replace one bounded operator rehearsal.

- [ ] Interrupt a bounded dated run after at least one commit, then use `retry-unresolved` on the same timestamp.
- [ ] Verify definitive jobs are not demoted, attempt history remains intact, and stale in-progress work is reclaimed.
- [ ] Demonstrate a changed current image does not reuse an FSN decision while identical current bytes can reuse detector-compatible OCR.
- [ ] Demonstrate a locked/invalid publication preserves SQLite and the previous-good workbook set.
- [ ] Run `validate-output` and reopen all four business workbooks plus the manifest.

Exit criterion: recovery is evidence-backed and no retry fabricates a new day or a false result.

## Phase 7 - performance and operational readiness

- [ ] Report total runtime; page/browser/gallery/download/decode/OCR stage totals; p50/p90/p95 FSN time; images per FSN; OCR calls per image; browser/cache/high-resolution percentages; and definitive rate.
- [ ] Project the approximately 1,800-FSN runtime from the reviewed sample and label the projection as such.
- [ ] Tune only from measurements, then rerun the accuracy gates after any material concurrency/timeout/resolution change.
- [ ] Test `scripts/daily_run.ps1` interactively under the same Windows account and virtual environment intended for Task Scheduler.
- [ ] Confirm backup, retention, monitoring, non-zero-exit alerting, and public-only outbound policy.

Operational target: 60-90 minutes for a complete daily input on the intended office machine/network, without weakening correctness or access controls.

## Phase 8 - controlled full rehearsal and final review

- [ ] Start a complete run only after Phases 3-7 pass and both `--full-run --confirm-full-run` flags are intentional.
- [ ] Record measured full runtime and all current unresolved causes; do not substitute historical results for this rehearsal.
- [ ] Independently review the final diff for false-`No` paths, gallery leakage, stale daily caching, retry chronology, and workbook contract.
- [ ] Resolve every correctness-critical review finding.
- [ ] Produce the requested 16-part engineering report with exact evidence and a clear gate decision.

## Release decision

Do not call the system production grade until the final deterministic checks, bounded live run, blind visual review, recovery rehearsal, workbook reconciliation, performance evidence, and independent final review are complete. Until then, the safe outcome is a hardened implementation with production acceptance still pending—not a fabricated success claim.
