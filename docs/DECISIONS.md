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
SELECT ... FROM jobs
WHERE status = 'queued' AND run_after <= now()
ORDER BY created_at
FOR UPDATE SKIP LOCKED
LIMIT 1
```

The claim is committed before the PDF is read. The row lock is not held during parsing, so a slow OCR cannot pin a database connection. If the worker dies, the row stays `running` until `JOB_VISIBILITY_TIMEOUT_SECONDS` (default five minutes). Another worker then treats that as a failed attempt and either schedules a retry or marks the job failed. When the original worker wakes up late, its success update is conditional on still owning the lease (`status = running` and `locked_by` is still itself). If it lost the lease, it throws away the pages it was about to write.

Enqueue, the document row, and the audit rows commit together. A crash between "file accepted" and "job exists" does not happen. A Redis queue would need an outbox or it would risk the opposite: a job with no document, or a document with no job.

What we gave up: Redis is better at very high rates and at pub/sub. This workload is large files and a small number of jobs. Polling once a second is a boring latency we can afford. `LISTEN/NOTIFY` would wake the worker faster and is easier to get wrong when connections drop. RQ or arq would have been less code and would have added a Redis service to run and to pay for. Celery would have been more machinery than the product needs.

Retries: a transient error goes back to `queued` with `run_after = now + backoff * 2^(attempt-1)`, capped at five minutes. The attempt counter increments when the job is claimed, so a crash still counts. A corrupt or encrypted PDF raises `PermanentJobError` and goes straight to `failed`. Waiting will not change the bytes. An operator retry is a separate, audited action that resets the counter. Uploading the same file is not a retry. That is the point of idempotency.

The job row is the current state. `audit_events` is the history. Resetting `attempt` on a manual retry does not erase the earlier `job.running` and `job.failed` rows.

`parse_document`, `extract_fields`, and `calculate` have handlers. A successful parse of an evidence document enqueues extraction. A successful extraction enqueues calculation. `evaluate_policy` and `render_outputs` stay in the check constraint and fail closed. An unknown kind must not sit in `queued` forever looking healthy.

Only `parse_document` changes `ingestion_status`. A later extract or calculate job must not mark a parsed document as parsing, failed, or requeued.

A follow-up is skipped when a `queued` job already exists for the same deal, kind, and document. A `running` job does not block a new enqueue, so a second document is not lost behind the one already in progress.

## Idempotency and versions

The sha256 of the bytes is the identity of the file. The object key is that hash. Storing the same bytes twice does not rewrite the blob. Two deals can share one blob and still have two document rows, because a deal is a case and the audit trail is per case.

Inside one deal, `(deal_id, sha256)` is unique. A second upload returns HTTP 200, the original document, and the original parse job. It appends `document.ingest.idempotent_replay` so the attempt is visible, and it changes no other row. If the first parse failed, the upload still will not start another one. The retry endpoint does, and it records who asked.

A different checksum of the same document type is a new version. The previous current row is marked not current and points at the new id. Only one current row per deal and type is allowed, by a partial unique index. Re-uploading an older checksum does not make that older version current again. The client can see `is_current`.

`version` is our sequence. `version_date` is the date on the document or the snapshot, when the caller knows it. They are different facts.

What we gave up: we hash the file in memory, up to 100 MB. A long RHP fits. A streaming hash to a temp file would handle larger files and is the change to make if the cap moves. Content-addressed storage also means a buggy writer that used the wrong key would not overwrite a good blob. That is safer than replacing bytes under a key.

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

This release writes `extracted_fields`, `extraction_runs`, `calculations`, `calculation_inputs`, `calculation_runs`, and conflict rows in `exceptions`. It does not write `policy_checks`, `output_artifacts`, or `approvals`. The `policy_packs` table is the place a team stores a pack. The bundled sample is loaded from JSON and is not inserted by the running path.

An extracted field must have a value, and it must cite a page or a section. A calculation with `exception_status = none` must have a numeric result. An open exception cannot carry a resolution. A resolved exception must name a person and a rationale. An approval that says `approved` or `rejected` must name the approver and the time. A pending approval must not.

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

## Policy packs are data, and they are not run

An investment policy is a pack: a code, a version, and a list of rules. Each rule has an id, a metric, a comparator, and a threshold. The threshold is data. The id does not encode the threshold and does not name an institution.

The bundled document is the **sample institutional policy**, `sample_institutional` version `1`, in `src/ipolens/policies/sample_institutional.json`. The same JSON is what a `policy_packs` row stores. JSON was chosen over YAML so the file is the JSONB document and the service does not take a YAML parser as a dependency. A team can replace the file, or insert another pack, without a code change. Loading a pack does not evaluate it.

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

Comparators are data too: `rating_at_least`, `gte`, `lt`, `lte`, `min_positive_years`. Holding percent, group allotment, and drawdown from cost are metric names in the pack. This release does not calculate them.

`GET /v1/policy-packs/sample-institutional` returns the pack with `evaluated: false`. No code path inserts a `policy_checks` row. A test after the pipeline asserts that table is empty, so a later change cannot quietly start deciding. Running these rules is milestone 3. This milestone only lays out the structure and the names.

Statuses the check table allows, for that later milestone: `pass`, `fail`, `conditional`, `manual_review`, `blocked`. `blocked` means the pack version or an input is uncertain, so the service must not conclude. That is different from `fail`, which means the issuer missed a threshold.

Exposure limits beyond this sample are additional rules in a pack, not a special eighth constant in code.

## Humans approve

There is no approve endpoint. The `approvals` table exists so the workflow has a home, and the check constraint refuses an approved row with no approver. That constraint is a backstop. It cannot prove a person clicked a button. The workflow that collects the click is a later milestone. Until then, the honest statement is: the service writes cited fields and formula results, and it has no code that writes an approval or a policy result.

Deal status stays `open`. The service does not move a case to `in_review` by itself. That would be the system advancing a decision.

## Auth is an API key and a role

Callers send `Authorization: Bearer <key>` or `X-API-Key`. The key is hashed with HMAC-SHA256 and a pepper, and only the hash is stored. API keys are random tokens, not passwords, so HMAC is enough. Passwords would use argon2 or bcrypt. Production must set `API_KEY_PEPPER` and must not set `SEED_DEV_KEYS`. The compose keys (`dev-analyst-key` and the others) are documentation, not credentials for a shared environment.

Roles: `analyst` and `admin` upload, retry, and queue extraction or calculation. `reviewer` and `approver` read. Admin is included in every write check so there is one break-glass role. Confidentiality (`public`, `internal`, `confidential`, `restricted`) is stored on the deal and the document and is not enforced yet. Saying that it is enforced would be false. Confidentiality-based access belongs with the review workflow.

An organisation's SSO belongs with the review UI, when there is a person at a browser. This stub is what scripts and the demo use. Adding a second login system now would be unused.

The raw key is not logged. Request logs record method, path, status, duration, and the request id.

## The audit log is append-only in the database

`record_audit` only inserts. A `BEFORE UPDATE OR DELETE` trigger raises if anything tries to change or remove a row. Truncate is not blocked by a row trigger. A locked-down production role should also have `TRUNCATE` revoked. The application user in compose is the table owner, which is normal for local Postgres and too powerful for production. That is called out so it is not described as a finished control.

Every transition we care about writes an event: deal created, document created, document superseded, idempotent replay, job queued, job running, job retry scheduled, job reaped, job failed, job succeeded, job retried, extraction completed, extraction replayed, calculation completed, calculation replayed, exception opened, and the document status changes that go with parsing. System actions have `actor_type = system` and a null actor id. User actions copy the role onto the event, so a later role change does not rewrite history.

The audit row stores `before` and `after` as JSON. It does not try to be a foreign key to every table, because the target table depends on `entity_type`. We do not delete the entities, so a dangling id is a bug we do not have a path to create.

`occurred_at` is the clock the actor used. Two rows in one request often share that clock, and a random id is not an order. `seq` is a database identity, and the API returns the trail in that order. Sorting only by time would hide cause and effect when a test or a retry passes an earlier clock.

## Migrations, logs, and the container

Alembic is the schema. Tests upgrade to head and then compare model columns to the database, so the migration and the models cannot drift quietly. `create_all` is not used.

API and worker both call `prepare_database` on startup. A Postgres advisory lock stops them applying the migration at the same time. The driver connect timeout is five seconds, so a database that accepts the DNS name and then never answers fails the retry loop instead of wedging the process. The entrypoint starts as root only long enough to `chown` the blob volume, then `gosu` drops to the `app` user. Running the whole container as root would have been simpler and worse. A named volume is created as root, which is why the chown exists.

Logs are one JSON object per line. Request id comes from `X-Request-ID` or is generated, and it is written onto the audit rows for that request via `request.state`. Relying only on a context variable would be fragile, because FastAPI runs sync routes in a thread pool.

FastAPI 0.165 turns on OpenTelemetry inside the app. The call it makes does not match the OpenTelemetry package that pip installs beside it, and the first request crashes. Telemetry is switched off in `create_app`. The JSON logs stay. Wiring OpenTelemetry back in is a one-line change once those two packages agree, and it should be a conscious choice with a collector, not a default that fails closed in the wrong direction.

`/health` does not touch the database. `/ready` does, and it reports queue depth. A database blip should fail readiness, not kill the process. Compose uses readiness as the API healthcheck so we can see when the demo is actually up.

Decimals leave the API as strings. A JSON number would be a float, and the point of `NUMERIC` was to avoid that.

## What the next milestone should not undo

- Do not fail an extract job because the prospectus is long. Regex and tables read every page. The model sees bounded windows, and a field that is not found stays missing.
- Do not let the model write `calculations.result_numeric`.
- Do not accept a model value whose quote is not at the stored offsets. Store it as unverified or drop it.
- Do not update an extracted field's value in place. Insert a new row that points at the old one, and flip `is_current`.
- Do not treat a prior note as evidence.
- Do not pick a value when two sources disagree. Raise an exception and store both candidates.
- Do not average two values that are inside tolerance. Keep the better source rank.
- Do not mark a policy check `pass` when the policy version or an input is missing. Use `blocked`.
- Do not evaluate the sample institutional policy until the rules run from the pack document. Do not put a threshold or an institution's name back into a rule id.
- Do not add an approval write that bypasses `approver_id` and `decided_at`.
- Do not describe confidentiality, rate limiting, or OpenTelemetry as present. They are not.
