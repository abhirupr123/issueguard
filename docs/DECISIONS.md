# Design notes

These are the choices in this service and the trade-off that comes with each one. They are written so they can be defended out loud. Later milestones should add a section here when they change one of these choices.

IPOLens helps an analyst or an investment team review any IPO's RHP or DRHP. The tagline is "see through an IPO, with citations." The system prepares cited facts, formula results, a place for policy checks, an exception report, and, later, a draft. A person approves. The service does not decide and does not trade.

It is a general product. A policy pack, a deal, and a document are inputs. Nothing in the schema, the rule ids, or the sample data is tied to one institution or one offering. The sample issuer in tests and in the demo PDF is fictional: Northwind Sensors Limited.

The product is judged by whether an extracted fact is real, whether a formula is exactly right, and whether a material number can be traced to a page. That is why a model is not allowed to own a number, and why ingestion keeps the original bytes and the page text stable before any model is called.

## The name

The project was called IssueGuard. The name said "guard", which sounds like a gate that accepts or rejects an issue. The product does the opposite of deciding: it shows the cited facts and leaves the decision to a person. IPOLens names that. The tagline is the product: see through an IPO, with citations.

The Python package is `ipolens`. Imports, `pyproject` metadata, the FastAPI title, the Compose project, the container database user and database name, and the `IPOLENS_SKIP_MIGRATIONS` environment prefix follow that name. The GitHub repository will be `abhirupr123/ipolens`. Old URLs redirect.

Alembic revision `0001_initial` is unchanged. No table, column, constraint, or index in that migration carried the old name, so there is no rename migration. `0002_extraction` revises `0001_initial`. Rewriting a merged revision id would break every database that already applied it.

## A new service, not a merge of the old repos

FactScope already has the operational shape we want: health checks, configuration from the environment, Docker, CI, structured logs. SpecGuard already has the domain shape: documents in, page-level evidence, deterministic rules, a person reviewing the result. Both stay where they are.

FactScope is AGPL. Copying it into this repo would put that license on a product that may be shown to an employer. The patterns were reimplemented. SpecGuard's parser normalises whitespace because it was searching prose. This parser does not, because a character span has to land on the same characters the analyst sees. SpecGuard also refused scanned PDFs. A scanned policy extract or a price-band advertisement is a real upload, so OCR is a real path.

What we gave up: we did not start with a thousand tests or a deployed URL. We started with a schema and an ingestion path we can explain.

## FastAPI, Postgres, one worker process

The API is FastAPI because the stages are HTTP plus long jobs, and the framework already gives request validation and OpenAPI. The database is Postgres because the queue, the audit log, and the financial rows want the same transactional store. SQLite or Turso would have been less to run and would have made `SKIP LOCKED`, check constraints, and an immutability trigger awkward or impossible.

The API and the worker are separate processes in `docker compose`. A parse of a long RHP should not sit inside the request that accepted the upload. Scaling later means more worker processes. They are safe to run together because of the claim query below.

What we gave up: there is no gunicorn in front of uvicorn yet. One API process is enough while uploads are rare and the heavy work is in the worker. When we deploy, gunicorn with uvicorn workers is the usual next step. An in-process rate limiter was also left out. FactScope has one, and it is honest for a single process. Here it would be a lie the moment two API processes run, so it waits for a shared store.

## A Postgres queue, not Redis

Jobs live in the `jobs` table. A worker claims one with:

```sql
SELECT ... FROM jobs AS candidate
WHERE candidate.status = 'queued' AND candidate.run_after <= now()
  AND NOT (
    candidate.kind = 'evaluate_policy' AND EXISTS (
      SELECT 1 FROM jobs AS upstream
      WHERE upstream.deal_id = candidate.deal_id
        AND upstream.kind = 'calculate'
        AND upstream.status IN ('queued', 'running')
    )
  )
  AND NOT (
    candidate.kind = 'render_outputs' AND EXISTS (
      SELECT 1 FROM jobs AS upstream
      WHERE upstream.deal_id = candidate.deal_id
        AND upstream.kind IN ('calculate', 'evaluate_policy')
        AND upstream.status IN ('queued', 'running')
    )
  )
ORDER BY candidate.created_at, candidate.id
FOR UPDATE SKIP LOCKED
LIMIT 1
```

A shared `created_at` used to be broken by `jobs.id`. Those ids are random. A correction that queued calculation and policy in one transaction therefore sometimes ran policy first. Policy rendered the corrected field against the previous calculations, and the calculation that followed queued a second policy run and a second file. Policy now stays queued until that deal's calculation is finished, and a render stays queued until calculation and policy are both finished. The render reads the snapshot when it runs, so a row that was queued early still writes the settled version. A second render of the same deal version, policy version, and template version is an idempotent replay.

The claim is committed before the PDF is read. The row lock is not held during parsing, so a slow OCR cannot pin a database connection. If the worker dies, the row stays `running` until `JOB_VISIBILITY_TIMEOUT_SECONDS` (default five minutes). Another worker then treats that as a failed attempt and either schedules a retry or marks the job failed. When the original worker wakes up late, its success update is conditional on still owning the lease (`status = running` and `locked_by` is still itself). If it lost the lease, it throws away the pages it was about to write.

Enqueue, the document row, and the audit rows commit together. A crash between "file accepted" and "job exists" does not happen. A Redis queue would need an outbox or it would risk the opposite: a job with no document, or a document with no job.

What we gave up: Redis is better at very high rates and at pub/sub. This workload is large files and a small number of jobs. Polling once a second is a boring latency we can afford. `LISTEN/NOTIFY` would wake the worker faster and is easier to get wrong when connections drop. RQ or arq would have been less code and would have added a Redis service to run and to pay for. Celery would have been more machinery than the product needs.

Retries: a transient error goes back to `queued` with `run_after = now + backoff * 2^(attempt-1)`, capped at five minutes. The attempt counter increments when the job is claimed, so a crash still counts. A corrupt or encrypted PDF raises `PermanentJobError` and goes straight to `failed`. Waiting will not change the bytes. An operator retry is a separate, audited action that resets the counter. Uploading the same file is not a retry. That is the point of idempotency.

The job row is the current state. `audit_events` is the history. Resetting `attempt` on a manual retry does not erase the earlier `job.running` and `job.failed` rows.

`parse_document`, `extract_fields`, `calculate`, `evaluate_policy`, and `render_outputs` have handlers. A successful parse of an evidence document enqueues extraction. A successful extraction enqueues calculation. A successful calculation enqueues policy evaluation, including when the calculation itself was an idempotent replay, so a new deal input or a pack change still gets a policy job. Policy evaluation, including a replay, enqueues `render_outputs`. An approval does too. An unknown kind must not sit in `queued` forever looking healthy.

Only `parse_document` changes `ingestion_status`. A later extract or calculate job must not mark a parsed document as parsing, failed, or requeued.

A follow-up is skipped when a `queued` job already exists for the same deal, kind, and document. A `running` job does not block a new enqueue, so a second document is not lost behind the one already in progress.

## Idempotency and versions

The sha256 of the bytes is the identity of the file. The object key is that hash. Storing the same bytes twice does not rewrite the blob. Two deals can share one blob and still have two document rows, because a deal is a case and the audit trail is per case.

Inside one deal, `(deal_id, sha256)` is unique. A second upload returns HTTP 200, the original document, and the original parse job. It appends `document.ingest.idempotent_replay` so the attempt is visible, and it changes no other row. If the first parse failed, the upload still will not start another one. The retry endpoint does, and it records who asked.

A different checksum of the same document type is a new version. The previous current row is marked not current and points at the new id. Only one current row per deal and type is allowed, by a partial unique index. Re-uploading an older checksum does not make that older version current again. The client can see `is_current`.

`version` is our sequence. `version_date` is the date on the document or the snapshot, when the caller knows it. They are different facts.

What we gave up: we hash the file in memory, up to 100 MB. A long RHP fits. A streaming hash to a temp file would handle larger files and is the change to make if the cap moves. A second put of the same bytes does not rewrite the blob. A put whose key is not the sha256 of those bytes is refused before anything is written. A put of different bytes under a key that already exists raises `StorageIntegrityError`. So does a read, or `verify_integrity`, when the bytes on disk no longer hash to the key. `STORAGE_CHUNK_BYTES` defaults to 0, which keeps the single-file layout. A positive value makes the local store write a chunk-hash manifest beside the file. `get` still returns the assembled bytes. If the assembled file is missing, `get` rebuilds it from the chunks after every chunk hash matches. A corrupted chunk is an integrity error even when the assembled file still looks intact, and a corrupted assembled file is an integrity error even when the chunks are intact. S3 implements the same `put`, `get`, and `verify_integrity` methods and checks the object body. CI runs the local store.

`storage_key` and `sha256` are both stored. Today they are equal. If the object layout changes later, the checksum on the document row still says what the file was.

Local disk implements the store. `STORAGE_BACKEND=s3` uses the same `put` / `get` interface against any S3-compatible endpoint. The local implementation is the one CI runs.

Extraction is idempotent on `(deal_id, document_sha256, schema_version)` in `extraction_runs`. A replay audits `extraction.idempotent_replay` and still enqueues calculation, because a new document on the same deal may have changed the facts. Calculation is idempotent on `(deal_id, engine_version, schema_version, input_fingerprint)`. The fingerprint is the sha256 of the current fields' ids, statuses, names, periods, labels, and values. Recomputing flips `calculations.is_current` off and inserts successors. A partial unique index allows one current row per deal, formula, and period. Periods are non-null strings so that index can see them. A SQL `NULL` period would not collide with another `NULL`.

## Page text and OCR

Each page is a row: page number, text, method, and how many images we saw.

- `pdf_text` when the embedded text is long enough (default 20 non-space characters).
- `ocr` when the text is short and pypdf can pull an image out of the page. The OCR engine is an interface. Production uses Tesseract. Tests use a fake. `OCR_ENABLED=false` swaps in an engine that fails the job instead of pretending.
- `no_text` when there is nothing to read. We store an empty string. We do not invent text, and we do not call that OCR.

The stored text only drops NUL bytes and turns newlines into `\n`. Spans in `extracted_fields` refer to that string. Collapsing spaces would make the spans lie. Extractors search that stored string, so a citation is an offset into it, not into a second normalised copy.

What we gave up: some scanned PDFs are one image painted in a way pypdf cannot extract. Those pages are `no_text`, which is visible, and a later milestone can render them with poppler before OCR. Doing that now would add poppler to every environment for a case we have not met yet. Tesseract missing is a permanent job error, not a retry loop. Installing a binary does not happen because we waited four seconds. The operator installs it and hits retry.

Encrypted PDFs are rejected. The bytes will not become readable on retry.

A financial table is recognised only when the header and the data rows are on the same page. A table that breaks across a page boundary is missed on purpose. Matching a header on one page to numbers on the next would cite the wrong page.

## The schema covers the whole pipeline

`0001_initial` created `users`, `deals`, `documents`, `pages`, `jobs`, `extracted_fields`, `calculations`, `policy_checks`, `exceptions`, `output_artifacts`, `approvals`, and `audit_events`.

`0002_extraction` extends the field and calculation tables and adds `extraction_runs`, `calculation_inputs`, `calculation_runs`, and `policy_packs`. `policy_checks` gains a nullable `policy_pack_id`. New columns on `extracted_fields`: `schema_version`, `stated_scale`, `canonical_unit`, `extraction_method`, `entity_label`. `validation_status` also allows `unverified`. New columns on `calculations`: `formula_id`, `formula_version` (existing rows, if any, backfilled as `legacy`), `blocked_reason`, `is_current`. `exception_status` also allows `blocked`.

`0003_policy_review` adds `policy_runs`, `deal_inputs`, and `exception_comments`. It extends `policy_checks` with the compliance-record columns (run, comparator, unit, applicability, lineage, reason, details, `is_current`) and adds `approvals.is_current`. Approval decisions gain `draft` and `in_review`. `pending` stays legal so a row written before this workflow still loads. The API writes `draft`, `in_review`, `approved`, and `rejected`.

`0004_outputs` adds `output_templates`, `ic_note_sections`, and `stage_timings`. It extends `output_artifacts` with the template, the policy version, the deal version, and the file checksum. Page text may be `tabular`. Exception status gains `superseded`: `resolved_at` and a rationale are set, and `resolved_by` stays null. That is not a human resolution.

`0005_outbox` adds `outbox_events`. A document ingest, a completed extraction, a policy evaluation, a rendered file, a reviewer correction, and an approval or a rejection insert one row in the same transaction as the change. The relay publishes that row. This table is not a second copy of the audit log. `audit_events` is the history a person reads, and the trigger keeps that history immutable. The outbox is the intent to tell another system. Its status moves from `pending` to `published` or `failed`.

The running path writes policy rows, deal inputs, approvals, rendered files, IC-note sections, and stage timings. The first evaluation of the sample pack inserts that pack into `policy_packs`.

An extracted field must have a value, and it must cite a page or a section. A calculation with `exception_status = none` must have a numeric result. An open exception cannot carry a resolution. A resolved or waived exception must name a person and a rationale. A superseded exception must not name a person. An approval that says `approved` or `rejected` must name the approver and the time. A pending approval must not.

Money-like columns are `NUMERIC(24, 6)`. Floats are not a place to put crore. Canonical money is INR in rupees. One crore is 10,000,000. One lakh is 100,000. The printed scale stays on the row. Quantities round half up to six decimal places, which is the scale of the column.

Status columns are strings plus check constraints, not Postgres enums. Adding a status is a readable migration. Enums are painful to alter.

`deal_id` is repeated on the rows that will be listed by case. The source of truth is still the foreign key chain. The copy is there so the audit screen does not join five tables. A later constraint can check that the copy matches the parent. It is not there yet, so application code has to set both from the same parent.

What we gave up: a smaller first migration. The unused output and approval tables can drift if we are careless. `tests/test_audit.py` checks that every model column exists in the database, and it inserts one realistic row into each pipeline table.

`is_current` is the only column we flip on an extracted field. A replacement is a new row that points at the old one. The value on the old row does not change.

## Source order is data, frozen on the row

When two documents disagree, the code must not silently pick. The order is: RHP, official exchange, issuer or lead-manager filing, anchor filing, investment policy, approved public snapshots, previous notes last. Previous notes are not evidence at all. Templates are not evidence. `other` is not evidence until someone classifies it. The exposure summary is an internal limit input, so it sits with the policy rather than ahead of the RHP.

`source_rank` is copied onto the document at ingest. If we later change the constant, old rows keep the rank they were stored with. History does not move.

`exchange_snapshot` and `public_snapshot` must have `source_retrieved_at`. Changeable market data has to show when it was retrieved. The API checks it and the database checks it again.

Evidence types that can carry cited issuer facts: `rhp`, `exchange_snapshot`, `issuer_filing`, `anchor`, `public_snapshot`. A policy file, a template, a prior note, and `other` are not extracted.

## Cited extraction

Deterministic extractors run first: one regex per issue-detail line, then a financial table and a peer table. The model runs only for fields those parsers did not fill, plus repeating fields such as key risks. The fake provider used in tests fills only a line that starts `Key risk factors: `, so the numbers in CI never come from a model.

A model proposal is a field name, a page, and a quote. A proposal without a quote is dropped. Unknown field names and unknown pages are counted as rejected and are not stored. The citation check is the acceptance test: the quote must equal the slice `page_text[start:end]`. Confidence is stored (1 for regex and tables, 0.75 for the fake provider) and is not a second gate. A confident wrong quote is still unverified.

The code default for `LLM_PROVIDER` is `none`, so a deployment that omits the variable does not pretend to call a model. Compose, `.env.example`, CI, and tests set `fake`. `bedrock` uses the Anthropic messages API through boto3 and refuses to call when `BEDROCK_MODEL_ID` is empty. `gemini` refuses to call when `GEMINI_API_KEY` is empty, and a failed request is stored as `gemini request failed` without the URL, because the URL carries the key.

A real offer document is often 400 to 600 pages. Failing the extract job once the stored text passes a single prompt limit would throw away the regex and table hits along with the model call, and the product would not be able to read a prospectus of that length. The deterministic extractors therefore always run over every page. There is no size limit on that pass.

The model is different. It never receives the whole document. Fields are grouped (offer terms, capital structure, objects, restated financials, rating, peers, risks). Each group is routed to candidate pages. A heading such as "Restated Financial Information", "Capital Structure", "Objects of the Issue", "Basis for Issue Price", "Risk Factors", or "Offer Document Summary" starts a section, and the section runs until the next known heading. A table-of-contents line is used only when that heading was not found, because a printed page number often is not the PDF page index. Keyword scores then add a page outside the section only when that page outscores the section itself. Pages with no section and no keyword are not sent. Sending every page anyway would be the failure we just removed, spread across more calls.

Those pages are packed into contiguous windows. Each call stays under `LLM_PROMPT_TOKEN_BUDGET` (default 8,000 tokens, estimated at four characters a token). The page number on the window is the stored page number. A page longer than one call is split on line boundaries into several calls that keep that same number, and the quote is located in the full stored page, so the citation check does not change. Proposals from every window are appended to the same candidate list. Agreement and disagreement still go through the existing conflict rules. Nothing is averaged, and nothing is picked silently.

A field that no extractor and no window produced is not given a value. An open `missing_field` exception names it, and any calculation that needed it stays `blocked`. The extract job still succeeds. A window that returns something other than JSON, or a model call that fails after the request is sent, is skipped and counted as `llm_windows_skipped`. The other windows and the deterministic fields still commit. A missing `BEDROCK_MODEL_ID` or `GEMINI_API_KEY` still fails that call before a request, because that is a bad configuration rather than a missing fact.

What we gave up: a fact that uses none of the group's keywords and sits outside the heading is left missing. We do not fall back to reading the whole prospectus with the model. A contents page that points at the wrong PDF page is ignored when the heading itself is present. An open missing exception is not closed automatically when a later document supplies the value, because closing an exception names a person.

Network providers are not exercised by CI. The fake provider and a static transport cover the quote requirement and the missing-credential path.

## Conflicts

Two current values for the same fact disagree when the gap is outside the tolerance: 0.1% relative for money, 0.01 percentage points for percents, 0.0001 absolute for ratios, and exact equality for share counts and lot sizes. Text agrees after stripping.

On a disagreement, both candidates are stored with `validation_status = conflict`. The older row's `is_current` flips off. The new row points at it. An `exceptions` row of kind `conflict` is opened. Numeric conflicts are `critical`. Text conflicts are `non_critical`. A later run opens another exception only when the set of candidate ids changed. Exceptions are not updated in place.

Unverified rows are not a party to a conflict. A bad quote must not knock out a cited value.

Within tolerance we do not average. The lowest `source_rank` wins, and the other field ids are linked as corroboration. Averaging 320 and 320.20 would invent a price no page printed.

## The calculation engine

The engine is pure functions over `Decimal`. It does not read the database and it does not call a model. `calc_job` loads current fields, runs the engine, and inserts results.

Definitions that are easy to get wrong, and that the tests pin down:

- Post-issue shares are pre-issue shares plus the cited fresh-issue share count. An offer for sale does not add shares. The share count is not derived from the fresh-issue amount divided by the price, because a band has two prices.
- P/E uses the latest restated year only. If that year's PAT is missing or unverified, the result is blocked. An older year is not a fallback. Historical `shares_outstanding` is cited and is not substituted for post-issue shares.
- Enterprise value is market cap plus total borrowings minus cash. Negative EBITDA is `negative_denominator`. Zero is `division_by_zero`.
- RoCE needs cited EBIT. EBITDA is not a substitute. Missing EBIT blocks only RoCE.
- Free float is post-issue public shares divided by post-issue shares. It is not 100 minus the printed promoter percent. Missing public shares blocks the result. Promoter dilution uses the printed percents, so a printed 53.33% stays 53.33 and is not rewritten as 40/75.
- Three-year CAGR uses two intervals between three consecutive year-ends. Non-consecutive years are blocked as not comparable. A non-positive start is blocked. The engine does not invent a year.
- Peer median: an odd count is the middle value. An even count is the average of the two middle values. Any unusable peer of that metric blocks the median. One bad peer must not disappear from the set.
- Fresh-issue share of the issue is the fresh amount over the issue size. It is not capped at 100 if the inputs say otherwise. Capping would hide a bad extraction.

`blocked` is the status the engine writes. `missing_input` remains in the check constraint so older rows still validate. A result number is stored only when `exception_status` is `none`.

Derived facts such as post-issue shares and the two market caps are fed back into later formulas. Their field ids are the cited leaves, so a market-cap result still points at the price and the share counts on a page.

## Policy packs are data, and the engine runs them

An investment policy is a pack: a code, a version, and a list of rules. Each rule has an id, a clause reference, a metric, a comparator, a threshold, a unit, and an applicability note. The threshold and the clause text are data. The id does not encode the threshold and does not name an institution.

The bundled document is the **sample institutional policy**, `sample_institutional` version `1`, in `src/ipolens/policies/sample_institutional.json`. The same JSON is what a `policy_packs` row stores. JSON was chosen over YAML so the file is the JSONB document and the service does not take a YAML parser as a dependency. A team can replace the file, or insert another pack, without a code change. `confirmed` is true only when the document says so. Fetching the pack does not evaluate a deal. Evaluating a deal is a queued job.

The seven rules, and the ids they replaced when the thresholds moved out of the id:

| Now | Was | Sample threshold |
| --- | --- | --- |
| `RATING_FLOOR` | `RATING_BBB_MINUS` | BBB-, outlook stable |
| `POST_ISSUE_MCAP_MIN` | `POST_ISSUE_MCAP` | 2000 INR crore |
| `PROFITABILITY_YEARS` | `PROFITABILITY_3Y` | 3 years |
| `FREE_FLOAT_MIN_PCT` | `FREE_FLOAT_10` | 10 percent |
| `HOLDING_LIMIT_PCT` | `BANK_HOLDING_1` | 1 percent |
| `GROUP_CONCENTRATION_MAX` | `GROUP_CONCENTRATION_50CR` | 50 INR crore |
| `STOP_LOSS_PCT` | `STOP_LOSS_5` | 5 percent |

`HOLDING_LIMIT_PCT` is the neutral name for the old single-name holding rule. The word "bank" does not belong in a rule id. The other ids moved for the same reason: a pack that wants a 2% holding limit or a 15% free float changes the threshold, not the code.

Comparators are data too: `rating_at_least`, `gte`, `lt`, `lte`, `min_positive_years`, `headroom`. The brief's names `GROUP_CONCENTRATION` and `STOP_LOSS_5` are the existing ids `GROUP_CONCENTRATION_MAX` and `STOP_LOSS_PCT`. The ids were not renamed again. Thresholds stay in the JSON.

`GET /v1/policy-packs/sample-institutional` returns the pack with `evaluated: true` and `confirmed: true`. `evaluated` means the service will run this pack. It does not mean a particular deal has been checked.

Statuses on a confirmed pack are exactly `pass`, `fail`, `conditional`, or `manual_review`, stored in lowercase to match the existing check constraint. `blocked` is the fifth status and is reserved for an unknown or unconfirmed pack version. In that case the overall conclusion and every check are `blocked`, with the reason that the pack version is unknown or unconfirmed. The service does not emit a pass or a fail for that version.

This changes an earlier note that a missing input would be `blocked`. A missing, unverified, conflicting, or low-confidence input is `manual_review`, and the reason plus the input ids are stored on the compliance record. A pass on uncertain data is not allowed. `fail` still means the recorded value missed the threshold.

Conditional is defined per rule, because several of the seven look binary:

- Rating meets the floor but the outlook is a watch or a direction other than stable.
- Only one end of the price band clears the market-cap floor. If either end is missing or uncertain, the check is manual review, not conditional.
- PAT is zero in a year and no year in the window is negative.
- The calculated free float and the public holding implied by the printed promoter percent disagree on the floor. The service does not pick one.
- The holding limit passes at only one end of the band.
- Group and industry exposure disagree on the cap, or only one of those exposures was supplied and it is within the cap.
- Allotment and acquisition prices differ, so two trigger prices are reported, and the stop is not already breached on every basis.
- A limit still has headroom and utilisation is at or above the watch level (90% in the sample pack).

The profitability window is the N years ending at the latest financial year present. The engine does not invent a missing year; a gap is manual review.

Issuer, annual, and exposure limits report limit, used, proposed, headroom, and utilisation percent. Headroom is `limit - used - proposed`. Utilisation is `(used + proposed) / limit`, computed on the unrounded values and then quantized for storage. A limit of zero is manual review for division by zero. A negative limit is manual review for a negative denominator. The rule is omitted when its limit input was not recorded, so a deal with no limit book is not forced into three extra manual reviews. The sample amounts in the JSON document that shape. The numbers that are evaluated are the deal inputs. If the pack version is unknown, those rules are not the ones emitted: the synthetic pack has one blocked `POLICY_VERSION` check.

The evaluation job is unique on `(deal, policy code, policy version, input snapshot hash)`. The hash covers current fields (including confidence), current calculations, deal inputs, the retrieval time of current market snapshots, and the pack JSON. A silent edit of the pack file, or a snapshot getting older, does not replay a stale conclusion.

A compliance test record stores the rule, the policy clause text, the threshold, the actual value, the status, the input lineage, the policy version, and a reviewer note.

## Exceptions and approval

Exception kinds are `missing_field`, `conflict`, `stale_market`, `unsupported_calculation`, `low_confidence`, and `policy_breach`. A policy failure is critical. A manual review is critical only for one of the seven mandatory rules. A conditional result is non-critical. A limit-rule manual review is non-critical. Re-running evaluation does not insert a second open row with the same dedup key. When the later pass no longer raises that key, the open row is marked `superseded`. It is not deleted, and it is not a human close: `resolved_by` stays null. A person still resolves or waives, and that close names the person and a rationale. A policy replay returns before this step, so it does not supersede.

The source hierarchy is configurable (`SOURCE_HIERARCHY`). The default order matches the ranks frozen by earlier releases: RHP, official exchange, issuer or lead-manager filing, anchor, investment policy, exposure summary, approved public snapshots, previous notes, template, other. Ingest stores `source_rank` from that configured order. A conflict stores the hierarchy's suggestion and `applied: false`. The suggestion is never written back as the chosen value. A reviewer resolves a conflict by picking one cited field id and writing a rationale. That inserts a new current field. Both original values stay on their rows.

A correction also inserts a new field (`extractor = human`, confidence 1, `supersedes_field_id`, `correction_reason`). The original `value_numeric` and `value_text` are not updated. The same transaction audits the new version and queues calculation. Calculation queues policy after the new calculation rows exist. The correction does not queue policy itself: that job would share the correction's timestamp, and the claim would sometimes run it before the calculation.

Approval statuses written by the API are `draft`, `in_review`, `approved`, and `rejected`. Only an approver (or admin) can approve or reject. The role is checked before the critical-exception gate, so an analyst receives 403 rather than 409. A deal cannot be approved while a critical exception is open. `draft` and `in_review` have a null approver and a null decision time. Deal status is still not advanced by the service.

The exception report and the audit export are reads. They do not write a second log. CSV and JSON are both available. Audit export columns are source file, page or section, original value, revised value, actor, action, rationale, timestamp, before, after, and version.

## Arithmetic stays unrounded until the stored result

Formula functions still quantize by default, so a direct call keeps the six-decimal results the unit tests already expect. The engine calls them with `rounded=False`, keeps the exact `Decimal` for the next formula (market cap into enterprise value, into a multiple), and quantizes once when it stores the row. Division by zero, a negative denominator, and non-comparable periods are still blocked results with no number.

## Humans approve

`POST /v1/deals/{id}/approvals` is the click. The check constraint still refuses an approved or rejected row with no approver and no time. That constraint is a backstop. The route is what collects the person.

Deal status stays `open`. The approval row records the decision. The service does not move the deal's own status to `in_review`.

## Auth is an API key and a role

Callers send `Authorization: Bearer <key>` or `X-API-Key`. The key is hashed with HMAC-SHA256 and a pepper, and only the hash is stored. API keys are random tokens, not passwords, so HMAC is enough. Passwords would use argon2 or bcrypt. Production must set `API_KEY_PEPPER` and must not set `SEED_DEV_KEYS`. The compose keys (`dev-analyst-key` and the others) are documentation, not credentials for a shared environment.

Roles: `analyst` and `admin` upload, retry, queue extraction, calculation, and policy evaluation, and record deal inputs. A reviewer corrects a field, resolves an exception, and comments. An approver comments and is the only role that approves or rejects. Admin is included in every write check so there is one break-glass role. Confidentiality (`public`, `internal`, `confidential`, `restricted`) is stored on the deal and the document and is not enforced. Saying that it is enforced would be false.

An organisation's SSO belongs with the review UI, when there is a person at a browser. This stub is what scripts and the demo use. Adding a second login system now would be unused.

The raw key is not logged. Request logs record method, path, status, duration, and the request id.

## The audit log is append-only in the database

`record_audit` only inserts. A `BEFORE UPDATE OR DELETE` trigger raises if anything tries to change or remove a row. Truncate is not blocked by a row trigger. A locked-down production role should also have `TRUNCATE` revoked. The application user in compose is the table owner, which is normal for local Postgres and too powerful for production. That is called out so it is not described as a finished control.

Every transition we care about writes an event in the same transaction as the change: deal created, document created, document superseded, idempotent replay, job queued, job running, job retry scheduled, job reaped, job failed, job succeeded, job retried, extraction completed, extraction replayed, calculation completed, calculation replayed, policy completed, policy replayed, exception opened, exception commented, exception resolved, field corrected, field resolved, deal input recorded, policy check noted, approval recorded, and the document status changes that go with parsing. System actions have `actor_type = system` and a null actor id. User actions copy the role onto the event, so a later role change does not rewrite history.

The audit row stores `before` and `after` as JSON. It does not try to be a foreign key to every table, because the target table depends on `entity_type`. We do not delete the entities, so a dangling id is a bug we do not have a path to create.

`occurred_at` is the clock the actor used. Two rows in one request often share that clock, and a random id is not an order. `seq` is a database identity, and the API returns the trail in that order. Sorting only by time would hide cause and effect when a test or a retry passes an earlier clock.

## Migrations, logs, and the container

Alembic is the schema. Tests upgrade to head and then compare model columns to the database, so the migration and the models cannot drift quietly. `create_all` is not used.

API and worker both call `prepare_database` on startup. A Postgres advisory lock stops them applying the migration at the same time. The driver connect timeout is five seconds, so a database that accepts the DNS name and then never answers fails the retry loop instead of wedging the process. The entrypoint starts as root only long enough to `chown` the blob volume, then `gosu` drops to the `app` user. Running the whole container as root would have been simpler and worse. A named volume is created as root, which is why the chown exists.

Logs are one JSON object per line. Request id comes from `X-Request-ID` or is generated, and it is written onto the audit rows for that request via `request.state`. Relying only on a context variable would be fragile, because FastAPI runs sync routes in a thread pool.

FastAPI 0.165 turns on OpenTelemetry inside the app. The call it makes does not match the OpenTelemetry package that pip installs beside it, and the first request crashes. Telemetry is switched off in `create_app`. The JSON logs stay. Wiring OpenTelemetry back in is a one-line change once those two packages agree, and it should be a conscious choice with a collector, not a default that fails closed in the wrong direction.

`/health` does not touch the database. `/ready` does, and it reports queue depth. A database blip should fail readiness, not kill the process. Compose uses readiness as the API healthcheck so we can see when the demo is actually up.

Decimals leave the API as strings. A JSON number would be a float, and the point of `NUMERIC` was to avoid that.

## Anchor files, snapshots, and superseded exceptions

An anchor file is evidence. CSV and XLSX are accepted for `anchor`, `public_snapshot`, and `exchange_snapshot`. An RHP stays PDF. A spreadsheet has no character offsets of its own, so each sheet is rendered to one page (`Sheet: title` and cells joined by ` | `) and the citation points at that text. The same workbook renders the same characters. Citing the xlsx bytes would not give a reviewer a quote they can find.

`captured_at` is not a second column. It is the form name for `source_retrieved_at`, which already feeds the stale-data check and the source rank. Two different clocks on one row would disagree about which snapshot is old.

Anchor formulas are emitted only when at least one anchor amount is cited. A deal with no anchor file does not grow a set of blocked calculations. If any cited amount is unusable, the whole book is blocked. One name is not dropped from the total. Top-5 and top-10 of a shorter book are 100 percent: that is the share of the names that exist. Category mix groups the printed label, not a normalised enum, so "MF" and "mutual fund" stay distinct.

When a later extraction or policy pass no longer raises an open exception, the row is marked `superseded` and an `exception.superseded` audit row is written. The row stays. `resolved_by` stays null. A person still resolves or waives. A policy replay does not supersede, because it does not recompute. A calculation id changes on every recompute, so a formula that is still blocked supersedes the previous row and opens a new one. The history is the point.

The schema version stays `ipo-note-1`. The new field names are optional. A required name would open `missing_field` on every prospectus that has no anchor book, and it would change the extraction idempotency key.

## Rendered outputs

The template is data: a sheet list, a section list, and labels, version `ipo-working@1`. One template serves mainboard and SME. The issue type selects the label. A row in `output_templates` with the same code and version replaces the bundled file. Each artifact stores the template version it used.

The render key is `(deal version, policy version, template version)` per file kind, with a partial unique index. The deal version hashes the current facts, calculations, policy checks, deal inputs, exception statuses, source capture times, and whether the current approval covers that snapshot. A correction or an approval therefore renders a new integer version. The previous file stays in the content-addressed store and stays downloadable. Re-running the same key audits `render.idempotent_replay` and writes nothing new. The worker does not claim that render while a calculation or a policy evaluation for the deal is still queued or running, so the file is the snapshot after those jobs, including when an earlier evaluation had already queued a render.

Calculated workbook cells are Excel formulas that reference the input cells. The engine's decimal sits in the next cell as text, so it does not become a binary float. The parity test recomputes the formula with `Decimal` and quantizes both sides to six places. That is the same arithmetic as the engine. Excel's own binary float can differ in the last place, and this service does not claim those two are identical. A value is labelled `EXTRACTED`, `CALCULATED`, or `NARRATIVE`. A missing figure is the text `not available` or `not applicable`. A real zero stays zero. Deal inputs are labelled `EXTRACTED` with source `deal input` and page `not applicable`, because they were typed by a person and have no prospectus page.

The IC note has ten sections. The recommendation is the sentence that a person writes it. It is not sent to the model. Other sections are drafted from verified facts and calculated results only. The fake provider writes a deterministic paragraph for tests. Every sentence that contains a number must cite `[fact:id]` or `[metric:id]`, and every number must match a stored numeric or an exact digit token from stored text. A rejected draft is replaced by a sentence that contains no digits. The Word file is the draft. The PDF is a reading copy of the same sections. A draft note stays on both until the snapshot is approved.

Stage timings are taken from `jobs.started_at` and `finished_at` for success, failure, and retry. Time to a first draft is the earliest succeeded render finish minus the earliest ingest start. It is a report, not a timer inside the formula engine.

What we gave up: we do not evaluate the workbook with Excel or LibreOffice. We do not stream a model token by token. We do not let a template drop the recommendation section. We do not byte-compare the sample files, because a workbook stores a timestamp even when the core properties are fixed. The samples under `samples/` are a small Northwind working, note, and anchor file so a reviewer can open them.

## Bounded workers and queue backpressure

`WORKER_CONCURRENCY` (default 2) is the number of claim loops in one worker process. Each loop calls `run_once`, so it holds one job. The loops are threads in that process. A second process is another set of loops. They share the `jobs` table. The claim is still `FOR UPDATE SKIP LOCKED`, so two loops cannot finish the same row, and a render still waits until calculation and policy for that deal are finished.

The first two policy jobs that need the bundled pack can insert it together. The insert uses a savepoint. The loser of the unique key reads the committed row and finishes the job, instead of failing the attempt.

The in-flight cap is per process on purpose. A global in-flight limit inside the claim query would make four worker processes no faster than two. The queue depth cap is global, because it is a count in Postgres.

`MAX_PENDING_JOBS` (default 100) counts rows in `queued` or `running`. A client ingest, extract, calculation, policy evaluation, render, retry, correction, deal input, or approval that would add a pending row takes a transaction advisory lock (`pg_advisory_xact_lock`), counts, and either inserts or raises. The HTTP response is 503 with `Retry-After` (`QUEUE_RETRY_AFTER_SECONDS`, default 5). The lock is the same one every insert uses, so two requests cannot both pass a check that saw one free slot.

The refusal is before the side effects of that request. A new upload does not write the blob and does not stage a document, a job, or an audit row. A correction that cannot queue the follow-up calculation is rolled back with the field change, so the deal is not left corrected and unqueued. An idempotent replay does not need a slot: the same checksum, or a follow-up that is already queued, still returns the existing row.

Worker follow-ups do not use that refusal. Parse queues extraction, extraction queues calculation, and so on, even when the count is already at the cap. An accepted document is allowed to finish. The follow-up can carry the count over the cap. The next client request then waits until a worker drains it. Shedding the follow-up would leave a parsed document that never calculates.

What we gave up: this is not a request-rate limiter. A quiet client can still upload until the queue is full, and a busy client is refused for the same reason. The cap is about work the database is holding, which is the resource that actually fills up. An in-process counter would be wrong the moment two API processes run. The count and the lock live in Postgres, so they are shared. There is still no rate limiter, and OpenTelemetry stays off.

## Defending the design

These are the choices a reviewer will ask about, and the point at which each one stops being the right choice. The numbers are the ones the process actually uses.

### A Postgres queue, with a lease and a depth cap

The work queue is the `jobs` table. A worker claims with `FOR UPDATE SKIP LOCKED`, commits the claim, and does the slow work without holding the row lock. `JOB_VISIBILITY_TIMEOUT_SECONDS` (300) is the lease. A worker that dies leaves the row `running` until that lease expires. The next claim treats it as a failed attempt. A late success is written only when `status` is still `running` and `locked_by` is still that worker. `MAX_PENDING_JOBS` (100) counts `queued` plus `running`. A client request that would add another pending row takes `pg_advisory_xact_lock`, counts, and either inserts or returns 503 with `Retry-After`. Two requests cannot both pass a check that saw one free slot. A worker follow-up is not refused: an accepted document is allowed to finish, and the next client request waits.

`WORKER_CONCURRENCY` (default 2) is the number of claim loops in one process. A second process is another set of loops. The cap on depth is global because it is a count in Postgres. The cap on in-flight work is per process on purpose: a global in-flight limit inside the claim would make four processes no faster than two.

Kafka, SQS, and Celery are the usual replacements, and they are the wrong default here. The product is large files and a small number of jobs. Polling once a second (`JOB_POLL_INTERVAL_SECONDS`) is a latency we can name. A broker would be a second store. The job row, the document row, and the audit row commit together. A queue outside Postgres either loses that, or it needs this same outbox to get it back. Celery would also mean operating a broker for a pipeline that already has five job kinds and a visibility timeout.

Leave this queue when any of the following becomes true:

- The pipeline needs a sustained completion rate above about 50 jobs per second. Each claim also inserts an audit row on the same database that holds the `NUMERIC` facts. That is the contention a broker would move out.
- More than about 20 worker processes are polling, and the claim query is among the top statements in `pg_stat_statements` by total time.
- A second consumer must observe the change without taking the job row. That consumer is the outbox, or later a change-data capture stream. It is not a second `jobs` table.
- Workers have to run in more than one region without a single Postgres primary. `SKIP LOCKED` follows the primary.

Until one of those is true, SQS is the smaller step if the only need is a work queue, and Kafka is the step if several services need a retained log. Adding either one only to replace `SKIP LOCKED` spends the operational cost before the database is the limit. The depth cap stays even if the broker changes. It is a limit on work the database is holding, which is the resource that fills up.

### A transactional outbox, not an inline publish and not CDC

The events are `document.ingested`, `extraction.completed`, `policy.evaluated`, `output.rendered`, `reviewer.correction`, `deal.approved`, and `deal.rejected`. Each insert is in the transaction that wrote the domain row. A rolled-back ingest, correction, or approval leaves zero outbox rows. An idempotent replay does not insert a second event: the replay did not create a new document, extraction, evaluation, or file.

The relay claims a batch with `FOR UPDATE SKIP LOCKED`, ordered by `created_at`, `id`, limited to `OUTBOX_BATCH_SIZE` (50). The row locks are held until that batch commits, so two relay loops cannot claim the same pending row. On success the row becomes `published` and `published_at` is set. On failure `attempts` increments and `next_attempt_at` becomes `now + OUTBOX_BACKOFF_SECONDS * 2^(attempt-1)`, capped at `OUTBOX_BACKOFF_CAP_SECONDS` (300). At `OUTBOX_MAX_ATTEMPTS` (5) the row becomes `failed` and is not claimed again. The same formula and the same cap are what the job queue uses. The event is not deleted. A lost row would be a lost intent.

`OutboxSink.publish` is the only delivery method. The default sink writes one structured log line and ignores a repeated `idempotency_key` in that process. `OUTBOX_SINK=webhook` POSTs the JSON body with an `Idempotency-Key` header. There is no Kafka client in the process. A crash after the sink accepts the event and before the commit leaves the row `pending`. The next attempt delivers it again. The sink has to treat that second call as the same delivery. The unique key on `idempotency_key` stops a second row from being inserted for the same fact.

Publishing HTTP or a broker inline, after the commit or before it, is the failure this table exists to remove. A commit followed by a failed POST loses the event. A POST followed by a rolled-back commit tells another system about a fact that does not exist. Change-data capture reads the WAL and does not need this table. It needs a replication slot, a connector, and someone to operate both. We do not run that. The outbox is the testable version of the same idea: the event is durable exactly when the domain row is.

Stay with the relay while one process can drain the table and a lag of a few seconds is acceptable. Move to a broker, or to CDC, when pending outbox rows stay above a few thousand during normal load, or the oldest pending row stays older than a minute while the sink is healthy, or more than one service must consume the stream. The log sink is enough until that second consumer exists.

### An immutable object store, not a mutable path

The object key is the sha256 of the bytes. Two deals can share one blob. Inside one deal, `(deal_id, sha256)` is unique, and a second upload of the same bytes returns the original document. The store matches that. Putting the same bytes again does not rewrite the file. Putting different bytes under an existing key raises `StorageIntegrityError`. Putting a key that is not the hash of the payload is refused before a file is created. `get` and `verify_integrity` recompute the hash. A file that has been edited on disk fails both.

`STORAGE_CHUNK_BYTES` (default 0) is the optional chunk index. A positive value splits the payload, records each chunk's hash in a manifest, and still returns the assembled bytes from `get`. Callers of `put` and `get` do not change. If the assembled file is gone, `get` rebuilds it from the chunks once every chunk hash matches. A bad chunk is reported even if the assembled file is still present, because a citation has to point at bytes we can still defend. A mutable path, or a key that is a filename, would let a later upload change the bytes a page citation refers to. The previous file would be gone. Content addressing keeps every rendered version downloadable, which is the same rule the output table already follows.

S3 uses the same three methods. It checks the object body, and when chunking is on it stores the same manifest and chunk objects and can rebuild a missing body from them. CI runs the local store. The default remains one file per hash so an existing volume keeps its layout.

### An append-only audit table, not a log file

`record_audit` only inserts. A `BEFORE UPDATE OR DELETE` trigger raises if anything tries to change or remove a row. Application logs are for the operator who is watching a process. They are not the record of who changed a number. The audit row stores `before` and `after`, the actor, and the role copied at the time, so a later role change does not rewrite history. `seq` is the order, because `occurred_at` can tie inside one request.

What this control is not: a row trigger does not stop `TRUNCATE`. The application user in compose owns the table, which is normal for local Postgres and too powerful for production. A locked-down role should also have `TRUNCATE` revoked. Describing the trigger as a finished production control would be false. It is the backstop that makes an accidental `UPDATE` fail in every environment, including CI.

### Exact decimal arithmetic, not floats and not a model

Money-like columns are `NUMERIC(24, 6)`. Canonical money is INR in rupees. Quantities round half up to six decimal places, which is the scale of the column. The engine is pure functions over `Decimal`. It does not read the database and it does not call a model. Formula helpers quantize by default so a direct call keeps the six-decimal results the unit tests expect. The engine calls them with `rounded=False`, keeps the exact `Decimal` for the next formula, and quantizes once when it stores the row. Decimals leave the API as strings. A JSON number would be a float, and the column type would have been wasted.

The workbook stores an Excel formula in the calculated cell and the engine's decimal in the next cell as text, so the value does not become a binary float. The parity test recomputes that formula with `Decimal` and quantizes both sides to six places. That is the same arithmetic as the engine. Excel's own binary float can differ in the last place. This service does not claim those two are identical, and it does not evaluate the workbook with Excel or LibreOffice. A model is not allowed to write `calculations.result_numeric`. A confident wrong quote is still unverified. Averaging two prices inside tolerance would invent a number no page printed, so the better source rank wins and the other field is corroboration.

### Bounded extraction windows, not a full-document prompt

Deterministic extractors run on every page. There is no size limit on that pass. A 400 to 600 page offer document must not fail the extract job. The model never receives the whole document. Fields are grouped, candidate pages come from section headings and keyword scores, and each call stays under `LLM_PROMPT_TOKEN_BUDGET` (default 8,000 tokens, estimated at four characters a token). A page longer than one call is split on line boundaries, and the quote is located in the full stored page, so the citation check does not change. A proposal is a field name, a page, and a quote. The quote must equal `page_text[start:end]`. A field that no window produced is a `missing_field` exception, and the calculation that needed it stays `blocked`. A window that returns something other than JSON is skipped. The other windows and the deterministic fields still commit.

What we gave up is a fact that uses none of the group's keywords and sits outside the heading. We do not fall back to reading the whole prospectus with the model. That fallback is the failure the window exists to remove: one prompt limit, or one context full of irrelevant pages, taking the regex and table hits down with it.

## Known limitations / not implemented

These three are stored, switched off, or absent. None of them is a control this service currently provides.

- Confidentiality RBAC is not implemented. `confidentiality` on the deal and the document is one of `public`, `internal`, `confidential`, or `restricted`. The value is stored and returned. No route checks it. An authenticated reader can read a deal whatever the label says. Roles gate who may upload, correct, and approve. They do not gate who may see a confidential deal.
- API rate limiting is not implemented. `MAX_PENDING_JOBS` refuses a new client enqueue when the queue is already at the cap. That is backpressure on work the database is holding. A quiet client and a busy client are refused for the same reason, and a client under the cap is not slowed down. An in-process limiter would be wrong as soon as two API processes run, so it is not present.
- OpenTelemetry is not implemented. FastAPI's built-in telemetry is switched off in `create_app` (`tracing`, `metrics`, and `logs` are all false) because the call it makes does not match the OpenTelemetry package pip installs beside it, and the first request crashes. The JSON logs stay. There is no collector, no trace export, and no metrics endpoint. Turning the flag back on is a package decision, not a claim that telemetry already works.

## What the next milestone should not undo

- Do not fail an extract job because the prospectus is long. Regex and tables read every page. The model sees bounded windows, and a field that is not found stays missing.
- Do not let the model write `calculations.result_numeric`.
- Do not accept a model value whose quote is not at the stored offsets. Store it as unverified or drop it.
- Do not update an extracted field's value in place. Insert a new row that points at the old one, and flip `is_current`.
- Do not treat a prior note as evidence.
- Do not pick a value when two sources disagree. Raise an exception and store both candidates.
- Do not average two values that are inside tolerance. Keep the better source rank.
- Do not mark a policy check `pass` on a missing, unverified, conflicting, or low-confidence input. That status is `manual_review`. Use `blocked` only when the pack version is unknown or unconfirmed, and then block the overall conclusion as well.
- Do not put a threshold or an institution's name back into a rule id. Do not delete an exception. When a later evaluation no longer raises it, mark it superseded and leave `resolved_by` empty.
- Do not keep a narrative number that is not a stored fact or metric. Do not let the system write a recommendation.
- Do not drop an older output version. A new render adds a version. The previous file stays downloadable.
- Do not apply the source-hierarchy suggestion. Show it, and let a reviewer pick a value.
- Do not add an approval write that bypasses `approver_id` and `decided_at`.
- Do not publish an event from the request after the commit. Insert the outbox row in the same transaction as the domain change.
- Do not overwrite an object whose sha256 already exists. The same bytes are a no-op. Different bytes are an integrity error.
- Do not describe confidentiality RBAC, API rate limiting, or OpenTelemetry as present. They are not.
