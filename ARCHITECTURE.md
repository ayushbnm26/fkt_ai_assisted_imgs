# Architecture

## Safety objective

The system answers one narrow question for each requested FSN: does any ordinary image in the exact active product gallery contain a confirmed lower-right `AI assisted` mark?

The architecture protects two asymmetric decisions:

- `YES` may short-circuit after one confirmed positive image.
- `NO` is permitted only after identity, ownership, completeness, download, decode, and OCR have all succeeded for the complete set of distinct accepted images.

Any missing proof is an unresolved state. This asymmetry drives the extraction adapter, state machine, retries, and Excel contract.

## Module boundaries

| Module | Responsibility | Explicit boundary |
|---|---|---|
| `config.py` | Typed defaults, validation, TOML loading, semantic fingerprint | The single source of operational limits. |
| `input_loader.py` | XLSX archive preflight, read-only loading, row preservation, FSN normalization, source hashing | Never writes the input workbook. |
| `flipkart_client.py` | Request-first HTML retrieval, redirect control, block detection, active-product identity | Does not collect images. |
| `gallery_extractor.py` | Provenance-preserving active-gallery extraction and completeness checks | Never falls back to generic Product JSON or page-wide image collection. |
| `browser_fallback.py` | Bounded Playwright capture of raw main response, rendered DOM, and scoped JSON | Captures evidence; it does not decide identity or ownership. |
| `image_fetcher.py` | URL/redirect/DNS/MIME/magic-byte/raster validation and bounded in-memory download | Treats every extracted URL as untrusted. |
| `ocr_detector.py` | Notebook-derived lower-right crops, preprocessing, Tesseract invocation, conservative phrase decision | Failure raises a typed unresolved error; it never returns a negative. |
| `pipeline.py` | Bounded queue, per-FSN deadlines/retries, stage orchestration, early positive stop, metrics | The only place that promotes complete work to `YES` or `NO`. |
| `state_store.py` | SQLite schema, transactions, attempts, image progress, exact-byte OCR cache, recovery | Canonical durable truth. |
| `exporter.py` | Source-order official/partial Excel projections and validation | Excel is replaceable output, not state. |
| `reports.py` | Immutable per-run JSON/CSV/Markdown evidence plus latest-run aliases | Does not alter canonical job results. |
| `logging_setup.py` | Concise console plus structured and text files | Avoids HTML/binary bodies and secret-bearing fields. |
| `run_lock.py` | Single-process ownership for one checkpoint | Refuses ambiguous or live competing ownership. |
| `sampling.py` | First-four plus seeded-random bounded selection | Records row numbers and stable order. |
| `cli.py` | Operator commands, path overrides, full-run guard, resource lifetime | No implicit full-workbook default. |

## Data flow

```text
read-only XLSX
     │ hash + normalize + preserve source rows
     ▼
SQLite input manifest ── seed unique jobs ── bounded selected scope
                                               │
                    ┌──────────────────────────┘
                    ▼
        HTTP product document (request first)
                    │
                    ▼
        exact active-FSN identity verification
                    │
                    ▼
        owned, ordered, complete gallery proof
                    │ unsupported/ambiguous structure
                    ├────────► Playwright evidence capture ─────┐
                    │                                           │
                    ◄──────────────── re-verify and re-extract ─┘
                    │
                    ▼
      validated image URL → bounded bytes → decoded raster
                    │
                    ▼
      lower-right OCR (moderate resolution; high only if borderline)
                    │
             positive? ─ yes ─► durable YES
                    │ no, and every distinct accepted image complete
                    └──────────► durable NO

Any exception/incomplete proof ─► typed unresolved status in SQLite
SQLite manifest + jobs ─► validated atomic official/partial Excel projection
```

Each stage receives typed data rather than a broad page object. `VerifiedProductPage`, `GalleryExtraction`, `GalleryMedia`, and `DownloadedImage` retain requested/active FSNs, source paths, strategy, index, hashes, and evidence needed for audit.

## Source identity trust boundary

FSNs are normalized as uppercase ASCII alphanumeric values and are URL-encoded into the fixed product endpoint. They are never interpolated into a shell command.

The request client:

- permits only credential-free HTTPS on exact configured Flipkart page hosts;
- disables automatic redirects and validates each redirect, with a finite redirect limit;
- bounds HTML size and requires an HTML MIME type;
- maps transport/status failures to typed retry policy;
- detects explicit CAPTCHA or block UI without broadly matching words inside legitimate embedded configuration.

Identity verification requires content-level evidence for the requested FSN. Recognized evidence includes exact initial-state product identifiers, matching Product JSON-LD `sku`, and selected product URL metadata. URL evidence alone is insufficient. Any authoritative identifier that conflicts with the request causes `PRODUCT_ID_MISMATCH`; a matching clue cannot outvote a conflict.

The raw `window.__INITIAL_STATE__` payload is accepted only from the observed `script#is_script` assignment prefix and is parsed as JSON. It is never evaluated as JavaScript. Malformed data is treated as missing evidence.

## Gallery ownership and completeness

### Preferred embedded-state path

The current adapter searches initial-state widget slots by semantic metadata, not a fixed slot number or CSS hash. A preferred gallery must have exactly one widget that carries both observed multimedia identifiers and an exact active-FSN tracking owner.

For each ordered entry, the extractor requires:

- a visible, well-formed item;
- per-item `tracking.productId` equal to the active FSN;
- contiguous list index and tracking position;
- either the exact image leaf or an explicit video marker;
- an HTTPS URL on the exact media-host allowlist for images.

Explicit YouTube/video items are recorded as rejected and never OCR inputs. Unknown media is not guessed to be an image.

Completeness is corroborated in two independent ways:

1. extracted image/video totals must match the page’s declared gallery counts;
2. normalized image asset identity and order must match the active-FSN Product JSON-LD image list.

Missing counts, disagreement, reordering, hidden/malformed entries, multiple widgets, or zero product images becomes `PARTIAL_GALLERY`, `GALLERY_AMBIGUOUS`, `GALLERY_NOT_FOUND`, or `NO_PRODUCT_IMAGES`—never a vacuous `NO`.

### Browser fallback hierarchy

Request-first extraction is attempted before browser capture. The pipeline invokes browser evidence only for gallery-not-found, gallery-ambiguous, or partial-gallery failures. It then verifies product identity again against the browser’s raw main-document response before using any fallback evidence.

Chromium starts lazily on the first fallback. One Playwright process/context is then reused; pages are semaphore-bounded and closed in `finally`. Routing rejects fonts and any resource that is not credential-free HTTPS on a Flipkart/Flixcart hostname. The capture contains:

- the raw main response, because hydration may remove initial-state evidence;
- a bounded rendered DOM snapshot;
- JSON accepted only from successful Flipkart HTTPS fetch/XHR responses after per-response, response-count, and aggregate-byte checks.

The browser is evidence collection, not an authorization shortcut. Network fallback is accepted only when one scoped response contains the same authoritative multimedia widget, exact widget/per-item FSN ownership, declared counts, and Product JSON-LD order agreement required from main-document state. Generic Product records are corroboration, not completeness proof. Rendered DOM is retained as diagnostic evidence only under the current adapter because it lacks an independently proven complete count/order boundary.

Hashed classes, broad `img` queries, generic Product JSON, thumbnails elsewhere on the page, and third-party telemetry are not ownership evidence.

## Image trust boundary

Gallery ownership does not make a URL safe. Before OCR, `ImageFetcher` independently enforces:

- credential-free HTTPS, port 443, and an exact observed CDN host;
- DNS resolution to globally routable addresses only;
- validation again on every redirect;
- finite redirect, byte, time, dimension, and pixel limits;
- image MIME type plus matching JPEG/PNG/WebP magic bytes;
- a single non-animated raster above the minimum dimensions;
- rejection of SVG, GIF, video extensions/MIME, HTML masquerading as an image, malformed data, and decode bombs.

Image bytes stay in memory and are not permanently accumulated by default. URLs and exact bytes are deduplicated independently: URL normalization avoids repeated gallery entries, while SHA-256 lets identical bytes reuse a completed OCR decision.

## OCR decision boundary

The detector preserves the supplied notebook’s three ratio-based lower-right regions and three preprocessing variants: grayscale/upscaled, CLAHE, and Otsu. Cropping happens before Tesseract. Each subprocess call has its own timeout and uses single-line page segmentation.

The match gate requires an anchored `AI assisted`-like phrase, including controlled OCR confusions such as `Al assisted`; the word `assisted` by itself cannot become positive. A score at or above the match threshold is confirmed. A score in the borderline band triggers a higher-scale confirmation pass for the strongest ROI; when the caller supplies a separately fetched high-resolution asset it is used, otherwise the same source is reprocessed at higher scale. In the pipeline, a borderline result that remains negative can trigger a 1500px asset recheck. Repeated weak readings do not combine into a positive.

The OCR cache key contains the exact image SHA-256 and a detector fingerprint derived from ROI definitions, scaling, preprocessing version, thresholds, detector version, Tesseract configuration, and Tesseract version. Changing OCR meaning therefore prevents stale cache reuse.

## State machine

```text
                         success with positive evidence
PENDING ──claim──► IN_PROGRESS ─────────────────────────► YES
   ▲                    │                                  │
   │                    ├─ all owned images clean ───────► NO
   │                    │                                  │
   │                    ├─ transient failure ─► RETRYABLE_ERROR
   │                    ├─ incomplete work ───► PARTIAL
   │                    ├─ manual safety stop ► BLOCKED
   │                    └─ permanent failure ─► TERMINAL_ERROR
   │
   └──── eligible retry/reset from RETRYABLE_ERROR or PARTIAL

stale IN_PROGRESS ─► RETRYABLE_ERROR (recovery transaction)
YES / NO ─► immutable; later failures and retries cannot demote or reverse them
```

`claim_job` increments a persisted attempt and creates an attempt row in the same transaction. Each definitive completion or failure is committed atomically with attempt details. `YES`/`NO` are idempotent for the same result and reject reversal.

Jobs carry stable status/error/stage/retry fields and sanitized evidence. Metrics retain identity verification/source names, active FSN, gallery completeness/ownership, latest-attempt counters, and prior attempt snapshots. Image state records gallery index, normalized URL hash, byte hash, OCR fingerprint/outcome, elapsed time, and evidence. The OCR cache is shared only for exact byte/configuration keys.

## Checkpoint and recovery model

SQLite is opened with WAL journaling, `synchronous=FULL`, foreign keys, a busy timeout, and a controlled writer protected by an in-process lock and a sibling process lock. The latter combines a persistent `.lock.guard` byte-range/flock target with tokenized `.lock` metadata. The input manifest records workbook hash, source path/order, counts, application/OCR/adapter versions, and semantic configuration fingerprint.

An unbound probe database has a separate provenance contract containing its exact FSN and application/adapter/config/OCR fingerprints. It rejects incompatible probe reuse and cannot subsequently accept a workbook manifest, preventing a supplementary FSN from contaminating workbook state/order.

At startup, stale `IN_PROGRESS` rows older than the FSN deadline plus cleanup grace are atomically reclassified as retryable. A clean cancellation records active work as `PARTIAL`. A resumed bounded scope:

- proves the source hash and all meaning-bearing version/configuration fingerprints still match;
- restores the stored selection, seed, command provenance, and absolute attempt ceiling;
- skips completed `YES`/`NO` jobs;
- claims eligible `PENDING`, `RETRYABLE_ERROR`, and `PARTIAL` jobs within the attempt allowance;
- preserves attempts, image evidence, and cache records.

Compatibility is intentionally split. Application version, adapter version, full OCR fingerprint, and meaning-bearing image/gallery/OCR/allowlist settings must match. Operational concurrency, most transport/browser timeouts, paths, logging, and retry knobs may be adjusted without relabeling committed evidence; resume still honors the persisted attempt ceiling for its active scope.

An abrupt process exit may leave `.lock` metadata. It is automatically removed only when it contains valid ownership data, belongs to the current host, and its PID is no longer alive. The `.lock.guard` file persists normally; an OS lock on its byte, not file existence, proves live ownership and prevents simultaneous stale-metadata recovery. Ambiguous metadata locks require operator review.

## Concurrency and time bounds

The pipeline uses a bounded `asyncio.Queue` sized at twice the page-worker count. Worker count is capped by selected FSNs and `page_concurrency`. This bounds pending work instead of creating one task per workbook row.

- Product requests reuse one pooled `httpx.AsyncClient` and a page semaphore.
- Image requests reuse a separate pooled client and semaphore.
- Images within an FSN are visited in gallery order, enabling the earliest safe positive stop; multiple FSNs still provide global image concurrency.
- OCR runs in worker threads behind an independent semaphore.
- Browser pages use their own low concurrency while reusing one browser/context.
- Export is serialized and occurs at a configured completion interval, plus command-end projection.

The complete attempt/retry loop is enclosed in one monotonic per-FSN deadline. Network, browser, image, and Tesseract operations have smaller nested timeouts. Retryable errors use bounded exponential backoff with deterministic jitter; a valid HTTP `Retry-After` delta/date can lengthen the delay, but cannot override the enclosing FSN deadline. Cancellation closes owned async/browser resources and leaves the FSN unresolved. Python cannot forcibly stop work already executing inside `asyncio.to_thread`; the limitations below describe that residual bounded work.

Defaults—page 4, image 8, browser 1, OCR 2—are intentionally conservative. Tune only from `timings.csv`, structured logs, error rates, and server response. Increasing concurrency after blocks or 429 responses is unsafe.

## Excel output model

XLSX is a ZIP archive and is not treated as an append-only transaction log. `StateStore` is canonical; export is a projection.

For each output workbook, the exporter:

1. reconstructs every original source row in source order;
2. writes a same-directory temporary XLSX;
3. closes and `fsync`s it;
4. reopens it with external links disabled;
5. verifies sheet, exact headers, row count, order, and allowed values;
6. replaces the named destination atomically.

If every row is definitive, it writes `ai_assisted_results.xlsx` and removes stale partial-mode files. Otherwise it removes any stale official workbook, publishes `unresolved_fsn.xlsx` first, and publishes `ai_assisted_results_partial.xlsx` with blank unresolved cells last. Before publication, existing outputs are durably copied without removing their public names and a `publishing` journal is atomically installed. Caught failures and the next export after an abrupt death restore the exact prior set; a durable `committed` phase makes recovery retain the new generation. Untrusted cell text is stored as literal text to avoid formula injection and is bounded to Excel’s cell limit.

An export failure cannot roll back or alter SQLite. The previous destination remains the last known-good projection.

Run evidence is separate from Excel publication. Each newly completed command writes immutable `run_summary.json`, `timings.csv`, and Markdown files beneath run-ID directories, then refreshes convenient top-level aliases. Structured/text logs and Excel projections remain shared/latest artifacts and should be archived with the immutable report when a complete evidence bundle is required.

## Failure model

`PipelineError` carries an error code, stage, retryability, and optional HTTP/URL/image index. Important categories are:

| Category | Typical codes | Outcome |
|---|---|---|
| Temporary transport/rate/service | `PAGE_TIMEOUT`, `HTTP_429`, `HTTP_5XX`, `IMAGE_DOWNLOAD_TIMEOUT`, `BROWSER_CRASH`, `OCR_TIMEOUT` | Bounded retry, then unresolved. |
| Identity/access safety | `ANTI_BOT_PAGE`, `CAPTCHA_DETECTED`, `PRODUCT_ID_MISMATCH`, `REDIRECT_OUT_OF_SCOPE` | Retry only where explicitly classified; never bypass. |
| Gallery proof | `GALLERY_NOT_FOUND`, `GALLERY_AMBIGUOUS`, `NO_PRODUCT_IMAGES`, `PARTIAL_GALLERY`, `IMAGE_LIMIT_EXCEEDED` | Browser evidence where eligible, otherwise unresolved/manual review. |
| Content safety | `INVALID_IMAGE_URL`, `INVALID_IMAGE_CONTENT`, `IMAGE_TOO_LARGE`, `IMAGE_DECODE_FAILED` | Unresolved, normally terminal for that evidence. |
| Whole-FSN guard | `FSN_DEADLINE_EXCEEDED` | `PARTIAL`; continue other FSNs. |

Persistence failures are allowed to escape the worker as fatal run errors because continuing after uncertain canonical state is unsafe. Excel failures are reported but do not change committed job results.

## Security properties

- Scraped HTML, JSON, metadata, filenames, URLs, and OCR text are data only.
- Python never evaluates or interprets scraped JavaScript; the raw initial-state assignment is parsed only as JSON. Playwright necessarily executes site JavaScript inside its Chromium context, with resource routing restricted as described above.
- No scraped instruction influences commands, configuration, filesystem paths, or access policy.
- Main page, browser subresource, and media destinations are HTTPS hostname-allowlisted at their respective boundaries; TLS verification remains enabled, and media DNS is preflight-checked against private/local destinations.
- Redirects are manual and revalidated.
- Workbook formulas/non-string FSN cells are rejected, external links are disabled, and exported text is formula-neutralized.
- XLSX archives are preflighted for compressed size, entry count, aggregate expansion, unsafe/encrypted paths, zero-size compression anomalies, and pathological compression ratios before openpyxl parsing.
- Logs exclude response bodies, image bytes, cookies, tokens, and browser profiles.
- No CAPTCHA solving, stealth, proxy rotation, credential capture, or access-control circumvention exists.
- Byte/pixel/queue/concurrency/deadline checks reduce exposure to malformed or adversarial content.

## Versioned site adapter and change control

`EXTRACTION_ADAPTER_VERSION` is stored with the checkpoint. Flipkart page structure is an external, volatile contract. A site change must be handled as follows:

1. preserve the failing page as a sanitized fixture;
2. prove current active-FSN identity and exact gallery ownership independently;
3. update the smallest site-specific adapter boundary;
4. add distractor, mismatch, ordering, and partial-gallery tests;
5. increment the adapter version;
6. rerun deterministic tests, one probe, and the bounded sample into a fresh or explicitly compatible checkpoint;
7. never weaken the rule by collecting all page images.

## Known architecture gaps to track

- Browser subresource egress is restricted by scheme/hostname to Flipkart/Flixcart domains, but it is broader than the exact main-page/media-host allowlists and does not preflight browser DNS.
- Product-page HTTP uses exact HTTPS hosts, TLS verification, and `trust_env=False`, but does not preflight/pin resolved public IPs.
- Media DNS validation is a preflight, not IP pinning; HTTPX can re-resolve between validation and connection.
- Playwright applies per-response, response-count, and aggregate accepted-JSON caps, but an individual body without a useful `Content-Length` is materialized before its post-read size rejection.
- A Pillow decode timeout bounds the awaiting caller, but cannot kill an already running worker thread.
- Every Tesseract child has its own hard timeout, but cancellation of the `to_thread` detector await cannot immediately kill the driver thread; it may continue launching the remaining individually bounded attempts after the FSN deadline and after async semaphore accounting has released the slot.
- Unexpected context pages are scheduled for immediate closure, but Chromium can transiently allocate a popup before the event-driven close task runs.
- Publication recovery depends on the durable journal and referenced previous-good backups remaining intact; missing or corrupt transaction evidence fails closed for operator inspection.
- Each new run has immutable JSON/CSV/Markdown paths, but the convenient top-level aliases, logs, and Excel projections remain replaceable latest-state artifacts.
- Stage counters/timings in a retried FSN report are latest-attempt metrics, whereas total elapsed includes earlier attempts/backoff; prior snapshots are available in `attempt_history` rather than aggregated into the top level.
- An all-unresolved processing command still returns exit code zero after recording structured outcomes; orchestration must inspect the report/export definitiveness.
- Clean interruption preserves canonical state and attempts a final partial projection; a reported projection failure still requires an explicit later `export`.
- One supplied positive image does not establish production OCR error rates; representative validation data remains an operator responsibility.

These gaps do not authorize converting incomplete work to `No` or weakening ownership checks.
