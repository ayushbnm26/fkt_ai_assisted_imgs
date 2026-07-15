# Validation protocol

Automated checks establish mechanics; they do not establish production OCR accuracy. Do not infer a false-negative rate from the supplied `img.webp` and a synthetic blank, and do not mark the production gates complete while the visual-review labels are blank.

## 1. Final deterministic gate

Run these commands after the final source edit and capture their exact output and duration in `artifacts/test_summary.txt`:

```powershell
python -m flipkart_ai_assisted validate-ocr
python -m pytest -q -m "not live"
python -m ruff check .
python -m mypy src
```

`validate-ocr` must detect the supplied full-resolution positive and pass the operational-resolution regression reported in its JSON: the 832-pixel result, whether high-resolution recovery was required, and the final result. The full suite additionally proves the two-fetch pipeline behavior. Supplying `--negative` is valid only for an independently labelled negative image.

## 2. Isolated live-validation configuration

Copy `config.example.toml` to `validation.toml` and use these validation-only values:

```toml
development_limit = 60
debug_retain_images = true
sample_seed = 20260713
```

The application default is 20 FSNs; 60 is the immutable development hard ceiling. Keep each live stage in separate state, output, log, and artifact directories so results and review images cannot be mixed. Live work is read-only, sequential or conservatively bounded, and must stop on CAPTCHA, 403, 429, or other access restrictions.

## 3. Regression probes

Probe the historical problem cases sequentially. Historical statuses are context, not current truth:

```powershell
$regressionFsns = @(
  'MTPG4XU3JQNGNEQT', 'PLWHB5UANNE3XHTM', 'MTPG4XUN8KH5P5NE',
  'MTPGYCBWGCRPU7KA', 'HOLFPH84YD6MGH8Y', 'MATGB8GGTZQKZ8AZ',
  'MATFGWJ2S2RSSXCM', 'CLKGVSJ8BXHZFGYH', 'XMPGHXMCBHB9ZVVM',
  'PSFFBHZTNBKPHD9Z', 'CDDHC5D4F6HKE6TS', 'BNFGG24B9HZGKRGP',
  'MATEFGWNWFGUHRX2'
)
foreach ($fsn in $regressionFsns) {
  python -m flipkart_ai_assisted --config validation.toml probe --fsn $fsn `
    --state-db "state/probes/$fsn/checkpoint.db" `
    --log-dir "logs/probes/$fsn" `
    --artifact-dir "artifacts/probes/$fsn"
  if ($LASTEXITCODE -ne 0) { throw "Probe failed for $fsn" }
}
```

Never reuse one probe checkpoint for another FSN.

## 4. Smoke and representative samples

First exercise the fresh-daily state/output path on 10-15 FSNs:

```powershell
python -m flipkart_ai_assisted --config validation.toml daily-run --limit 12 `
  --state-db state/validation_smoke/checkpoint.db `
  --output-dir output/validation_smoke `
  --log-dir logs/validation_smoke `
  --artifact-dir artifacts/validation_smoke
python -m flipkart_ai_assisted --config validation.toml validate-output `
  --state-db state/validation_smoke/runs/<IST_TIMESTAMP>/checkpoint.db `
  --output-dir output/validation_smoke
```

Replace `<IST_TIMESTAMP>` with the timestamp printed by `daily-run`. Without an explicit `--state-db`, `validate-output` resolves the newest dated checkpoint beneath the configured state root.

If access, extraction, and timing are healthy, run a seeded 40-60 FSN representative sample:

```powershell
python -m flipkart_ai_assisted --config validation.toml sample --sample-size 60 --seed 20260713 `
  --include-fsn MATEFGWNWFGUHRX2 `
  --state-db state/validation_review/checkpoint.db `
  --output-dir output/validation_review `
  --log-dir logs/validation_review `
  --artifact-dir artifacts/validation_review
```

`sample` uses first-four-plus-seeded-random membership. Repeat `--include-fsn FSN`
to force additional workbook FSNs into the fixed sample size; forced members consume
random slots, and invalid, absent, or oversized forced sets fail before network work.
`daily-run --limit N` uses the first N unique FSNs and must not be described as a
seeded random sample. Do not run a full approximately 1,825-FSN rehearsal until both
bounded stages and the visual review are healthy.

## 5. Blind visual review

Open `artifacts/validation_review/manual_review/index.html`. Before reading detailed OCR evidence, label every retained accepted current-gallery image in `artifacts/validation_review/manual_validation.csv`. Leave genuinely uncertain labels blank; never invent a label.

The reviewed set must include:

- every predicted `Yes`;
- every `Can't Confirm` in the bounded sample, including its accepted gallery images and failure reason;
- at least 15 randomly selected `No` FSNs;
- the historical regression probes and supplied positive.

For each FSN check exact active-product identity, accepted gallery membership/index, explicit video/distractor exclusion, visual phrase label, program result, and retained crop/hash. Have an independent reviewer label the images without first seeing the program prediction when possible.

Every disagreement must be assigned to extraction, retrieval, decode, preprocessing, OCR, phrase decision, or manual labelling. Fix the cause, add a regression, rerun the affected bounded set, and record the result in `artifacts/validation_review/manual_validation_report.md`. If independent visual inspection is not completed, state that it remains pending.

## 6. Acceptance calculations

Calculate definitive rate as `(Yes + No) / selected FSNs`. Report exact values for:

- `Yes`, `No`, and `Can't Confirm` counts;
- failure codes and stages;
- reviewed false positives, false negatives, and unexplained discrepancies;
- browser fallback, cache hit, and high-resolution fetch percentages;
- total runtime and p50/p90/p95 per-FSN time;
- projected 1,800-FSN wall time.

Targets are at least 95% definitive (98% stretch), zero known reviewed false negatives, zero unexplained reviewed false positives, and retained evidence for every `Yes`. A site block or unsupported structure is a measured limitation, never permission to fabricate `No`.

## 7. Recovery and publication gate

Deterministic tests cover stale-work reclamation, definitive-result preservation, exact-byte cache compatibility, locked destinations, validation failure, transaction rollback, source order/duplicates, literal formula-like cells, and previous-good output recovery. In addition, rehearse on a bounded checkpoint:

1. interrupt after at least one committed FSN;
2. run `retry-unresolved` against that same dated checkpoint;
3. verify the timestamp did not change and definitive attempt history was preserved;
4. close any workbook opened in Excel, rerun publication, and run `validate-output`;
5. verify all four business workbooks and `run_manifest.json` exist, while `validate-output` specifically reconciles the full and Yes-only workbooks to SQLite.

The final release report must distinguish automated failure-injection evidence from an operator interruption rehearsal and must not claim either was run when it was not.
