# Architecture

## Safety contract

The system answers one question for each requested FSN: does an ordinary image owned by the active Flipkart product gallery contain the anchored phrase `AI assisted`?

The decision is deliberately asymmetric:

- `Yes` requires exact active-product/gallery provenance and one confirmed image. The positive stores the image byte hash, dimensions, gallery index, detector fingerprint, OCR evidence, and a small evidence crop.
- `No` requires exact product identity, a proven complete ordinary gallery, and successful negative processing of every distinct accepted image at the required high-resolution decision stage or through a compatible exact-byte cache entry.
- Every other state projects as `Can't Confirm`. Missing ownership/completeness proof, a block, conflict, timeout, failed fetch/decode/OCR/evidence write, deadline, or unexpected exception can never become `No`.

SQLite is canonical. Excel is a validated business projection, never the source of a decision.

## Module boundaries

| Module | Responsibility | Boundary |
|---|---|---|
| `config.py` | Typed settings, validation, TOML loading, semantic fingerprint | Central source for limits and timeouts. |
| `input_loader.py` | XLSX preflight, read-only loading, source hash, FSN normalization/order | Never saves the source workbook. |
| `flipkart_client.py` | Bounded request-first HTML retrieval, redirects, blocks, identity evidence | Does not select images. |
| `gallery_extractor.py` | Active-FSN gallery ownership and completeness | Never collects page-wide images. |
| `browser_fallback.py` | Bounded raw response, rendered DOM, and scoped network JSON capture | Supplies evidence; it does not decide a result. |
| `image_fetcher.py` | Untrusted URL, redirect, DNS, MIME, magic-byte, size, raster and decode checks | Returns only validated in-memory rasters. |
| `ocr_detector.py` | Multi-ROI preprocessing, Tesseract calls, anchored phrase decision and fingerprint | OCR failure raises a typed unresolved error. |
| `evidence.py` | Atomic positive crop/provenance retention and opt-in review packs | A retention failure prevents `Yes`; normal runs do not retain all images. |
| `pipeline.py` | Per-FSN orchestration, deadlines, retries, high-resolution policy, result promotion | The only component that promotes work to `Yes` or `No`. |
| `state_store.py` | SQLite jobs, attempts, image state, exact-byte cache, metadata and recovery | Durable truth and transactional state transitions. |
| `run_lock.py` | Single-writer ownership for one checkpoint | Fails closed on ambiguous ownership. |
| `exporter.py` | Three-value workbook projection, comparisons, validation and atomic replacement | Does not alter job decisions. |
| `reports.py` | JSON/CSV/Markdown technical metrics | Observability only. |
| `sampling.py` | First-four-plus-seeded-random bounded selection | Does not mutate input. |
| `cli.py` | Operator commands, fresh daily snapshots, safe second pass and resource lifetime | Requires explicit bounded or dual-confirmed full scope. |

These boundaries keep a page-parser change, OCR failure, evidence-write problem, or Excel lock from corrupting unrelated completed FSNs.

## Processing flow

```text
read-only XLSX -> fingerprint + source-order manifest -> fresh PENDING jobs
                                                        |
                              bounded product-page fetch or eligible browser capture
                                                        |
                                   exact active-FSN identity verification
                                                        |
                                  owned, complete ordinary gallery proof
                                                        |
                            for each distinct accepted image in gallery order
                                                        |
                         validated moderate bytes -> OCR screen -> current high asset
                                                        |
                 one confirmed phrase ------------------+---------------- all negative
                           |                                               |
                          Yes                                             No

any missing proof or failed stage --------------------------------> Can't Confirm
```

Videos and unknown media are recorded as rejected evidence. Reviews, recommendations, sibling variants, banners, logos, and decorative DOM images never enter the accepted set.

## Product identity and gallery proof

FSNs are normalized uppercase ASCII alphanumeric values and URL-encoded into a fixed HTTPS product endpoint. Redirects are followed only within configured page hosts. HTML type/size, status, explicit blocks, and content-level identity are checked before extraction.

Identity can be supported by recognized initial-state, structured-data, or selected-product evidence. An authoritative conflicting FSN always wins over a matching clue and produces `PRODUCT_ID_MISMATCH`; the requested URL alone is insufficient.

The preferred gallery path finds the unique multimedia widget owned by the active FSN. It requires per-item ownership, valid contiguous positions, explicit media type, accepted image URLs, and declared-count evidence. Canonical asset sets are used where CDN host, quality, dimension, or harmless order variants do not change business ownership. A Product JSON-LD image list may corroborate an exact set or strict subset of the owned set, but any JSON-LD asset outside that set fails proof. JSON-LD alone is never a complete gallery.

The rendered-DOM path is intentionally narrow: it requires the explicit primary-gallery marker, matching FSN, an explicit image count, valid gallery URLs, and an exact JSON-LD set. Generic `img` tags and generic Product JSON are not fallbacks.

Browser capture is eligible after bounded request timeout/5xx transport failure, missing identity, or gallery-not-found/ambiguous/partial extraction. Captured identity and gallery evidence are reverified. It is not invoked to bypass CAPTCHA, HTTP 403/429, or an identity conflict.

## Image and detector boundaries

Every extracted URL remains untrusted. The fetcher permits credential-free HTTPS on configured Flixcart hosts, checks public DNS destinations and every redirect, bounds bytes and pixels, validates MIME plus magic bytes, rejects unsupported/animated content, and decodes in memory. Duplicate URLs and exact bytes are tracked without weakening gallery completeness.

Detection uses multiple lower-right crops and broader bottom regions, several contrast/threshold routes, bounded Tesseract page-segmentation attempts, and normalization for measured OCR confusions. A similarity match must contain an AI-like anchor adjacent to an assisted-like token; `assisted` alone and unrelated AI text cannot produce `Yes`.

A complete moderate-resolution miss is only a screen. The pipeline obtains the current larger gallery asset and performs the high-resolution decision pass unless the validated bytes are identical. A missing or failed high-resolution pass is `Can't Confirm`, never `No`. Per-call Tesseract timeout, a per-image aggregate OCR budget, and the enclosing FSN deadline prevent one difficult image from consuming the run indefinitely.

The cache key is `(image_sha256, detector_fingerprint)`. The fingerprint includes detector code/policy, OCR limits, Python and image/OCR dependency versions, Tesseract executable/version/traineddata identity, and Unicode behavior. A cached negative can support a result only at the required high-resolution decision stage. Cached positive evidence is recontextualized to the current FSN, gallery index, URL, dimensions, and newly retained crop.

## Daily freshness and retry policy

`daily-run` creates `state/runs/<IST_TIMESTAMP>/checkpoint.db` and a new pending job set. It never imports prior FSN decisions, gallery memberships, image states, or attempts. It may import only exact-byte OCR cache rows from the newest earlier compatible checkpoint; current product pages, galleries, and image URLs are still fetched. Consequently a removed or replaced positive cannot be carried forward by FSN status.

After the first pass, a controlled allowlist of transient technical failures can be requeued with fresh clients, lower concurrency, and longer bounded timeouts. CAPTCHA, HTTP 403/429, and product mismatch are excluded. `retry-unresolved` normally resolves the newest dated checkpoint and republishes the same timestamp; it never demotes an existing definitive result.

## State, recovery, and error isolation

SQLite uses WAL, `synchronous=FULL`, short `BEGIN IMMEDIATE` transactions, immutable attempt records, atomic job completion, per-image state, run metadata, and input/version bindings. A process/OS lock prevents two writers from owning one checkpoint. Stale `IN_PROGRESS` work can be reclaimed while prior attempt evidence remains available.

Stage errors are typed by code, stage, retryability, optional HTTP status, URL, and image index. Each FSN runs behind bounded page/image/browser/OCR concurrency and an independent deadline. Exceptions are converted to an unresolved job record; other FSN workers continue. Resource acquisition is paired with cleanup, and bounded detector work is allowed to finish before its concurrency permit is released.

Ctrl+C preserves committed state and attempts a final projection. An abrupt exit can leave reclaimable in-progress work but cannot turn it into `No`.

## Evidence, reports, and publication

Every `Yes` atomically writes a small crop and JSON provenance under `artifacts/positive_evidence`. With `debug_retain_images=true`, accepted images are retained for a bounded validation run and indexed by `artifacts/manual_validation.csv` and `artifacts/manual_review/index.html`; visual labels start blank. Retention duration is recorded, while deletion/archival is an operator policy.

Daily business output is published under `output/runs/<IST_TIMESTAMP>/` and mirrored under `output/latest/`:

- `ai_assisted_results.xlsx`
- `ai_assisted_yes_only.xlsx`
- `newly_detected_yes.xlsx`
- `no_longer_detected_as_yes.xlsx`
- `run_manifest.json`

Every business workbook has one `Results` sheet and exactly `FSN`, `AI Assisted Image Present?`. The full workbook preserves all source rows and duplicates with only `Yes`, `No`, or `Can't Confirm`. The Yes-only workbook contains current `Yes` rows. A no-longer row may currently be `No` or `Can't Confirm` and must be interpreted accordingly. A separate `unresolved_fsn.xlsx` and JSON/CSV/Markdown/log records carry diagnostics.

Each workbook bundle is written to same-directory temporary files, flushed, reopened, validated, and atomically replaced under a durable journal with previous-good backups. Manifests are atomic JSON writes. `validate-output` reconciles the full and Yes-only workbooks to the selected SQLite checkpoint.

## Security properties and remaining limits

The workflow is read-only and credential-free. It does not solve CAPTCHAs, rotate proxies, use stealth plugins, or modify Flipkart. Source values are not executed, embedded JSON is parsed rather than evaluated, logs omit response bodies and secrets, and Excel cells are literal strings to prevent formula injection.

Current residual risks include live markup drift, DNS preflight/connection time-of-check differences, browser response bodies that may be materialized before post-read limits, and decode work that cannot be forcibly killed once a Python worker thread has started. Deploy behind a public-only outbound boundary when possible and keep browser concurrency at one.

The architecture enforces conservative mechanics, but production accuracy remains an evidence question. The final deterministic run, bounded live sample, 40-60 FSN visual review, recovery rehearsal, and measured performance gates must be recorded after the last code change. Historical results are regression context, not current acceptance evidence.
