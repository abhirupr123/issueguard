# IPOLens

See through an IPO, with citations.

IPOLens helps an analyst or an investment team review an IPO's red herring prospectus (RHP) or draft red herring prospectus (DRHP). It stores the offer documents, keeps a citation for every extracted fact, and computes the working numbers from those facts with ordinary arithmetic. A person approves. The service does not decide and does not place an order.

The sample issuer in the docs, the tests, and the demo PDF is fictional: **Northwind Sensors Limited**. No real prospectus is shipped.

This repository includes document ingestion, cited field extraction, and the deterministic calculation engine. Investment-policy evaluation, the exception workflow, and the Excel / IC-note renderers are designed and not run.

## What this release does

**Ingestion.** `POST` a PDF onto a deal. The file is stored under its sha256. Uploading the same bytes again returns the original document and does not parse it again. A worker reads each page and stores the text with the page number. Embedded text is used as-is. A page that is only an image goes through an OCR interface (Tesseract when it is installed). A page with neither is stored as `no_text`. Nothing is invented. Transient errors retry with exponential backoff. A corrupt PDF fails immediately. A crashed worker's job is reclaimed after a visibility timeout.

**Cited extraction.** After a successful parse of an evidence document, the worker queues `extract_fields`. Regex and table parsers run on every page, with no size limit, so a 500-page prospectus does not fail the job. A model may then propose a missing value, but only as a page number plus a verbatim quote, and only from a bounded window of the pages that look relevant: a heading or a contents line such as "Risk Factors" or "Restated Financial Information", plus a keyword score. Each call stays under `LLM_PROMPT_TOKEN_BUDGET`. The quote has to appear at the stored character offsets or the field is `unverified` and is never treated as accepted. A field that nobody found is a `missing_field` exception, and the calculation that needed it is `blocked`. Money is stored in rupees, with the printed scale (crore, lakh, thousand, unit) kept beside it. The schema version is `ipo-note-1`. The same document checksum and schema version do not extract twice.

**Conflicts.** When two current sources disagree beyond a tolerance, both candidates stay stored and an exception is opened. The service does not pick one. Within tolerance it keeps the better source rank and records the other field as corroboration. It does not average them.

**Calculations.** A successful extraction queues `calculate`. The engine is pure Python `Decimal`. Each result stores a formula id and version, the input field ids, the inputs used, and the output. If an input is missing, unverified, or in conflict, the result is `blocked` with a reason and no number. The engine does not guess.

**Policy pack, not yet evaluated.** The seven checks an investment team often wants — rating, post-issue market cap, three-year profitability, free float, a single-name holding limit, group concentration, and a stop-loss — ship as the bundled **sample institutional policy**. Rule ids and thresholds are data in JSON. `GET /v1/policy-packs/sample-institutional` returns that document with `evaluated: false`. Nothing writes a `policy_checks` row.

**Audit and roles.** Every state change appends a row to `audit_events`. The database rejects updates and deletes on that table. Callers authenticate with an API key. Roles are `admin`, `analyst`, `reviewer`, and `approver`. Analysts and admins upload and queue work. Everyone authenticated can read. Reviewers cannot upload or queue extraction.

## What the product commits to

- An extracted value cites a document, a page, and a character span into the stored page text. A quote that is not at those offsets is unverified.
- Calculation results are `NUMERIC`. A model does not write `calculations.result_numeric`.
- Page text is stored without collapsing spaces, so a character span still points at the source. Each document keeps its sha256.
- A missing or unverified input blocks a calculation. It is not a pass and it is not a guessed number.
- History is append-only. An approval row cannot be marked approved without naming a person. No code writes that table yet.
- Confidentiality is stored on the deal and the document. It is not enforced. There is no rate limiter. OpenTelemetry is switched off.

## Architecture

```mermaid
flowchart TB
  subgraph callers [Callers]
    Analyst[Analyst]
    Reviewer[Reviewer]
    Approver[Approver]
  end

  subgraph running [This release]
    API[FastAPI]
    Worker[Worker]
    DB[(Postgres)]
    Blob[Object storage]
  end

  subgraph later [Later]
    Policy[Policy evaluation]
    Render[Excel working and IC note]
    Human[Human correction and approval]
  end

  Analyst -->|API key| API
  Reviewer --> API
  Approver --> API
  API -->|store by sha256, enqueue, audit| DB
  API --> Blob
  Worker -->|claim with SKIP LOCKED| DB
  Worker --> Blob
  Worker -->|page text or OCR| DB
  Worker -->|cited fields| DB
  Worker -->|Decimal results| DB
  DB --> Policy
  DB --> Render
  Render --> Human
  Human -->|the only writer of an approval| DB
```

A parsed evidence document continues on its own. The worker enqueues extraction, then calculation. `evaluate_policy` and `render_outputs` are still rejected so they cannot sit in the queue looking healthy.

```mermaid
sequenceDiagram
  participant Client
  participant API
  participant DB as Postgres
  participant Worker

  Client->>API: POST PDF
  API->>DB: document, parse job, audit
  Worker->>DB: claim parse, store pages
  Worker->>DB: queue extract_fields
  Worker->>DB: cited fields, or an exception when sources disagree
  Worker->>DB: queue calculate
  Worker->>DB: formula results, blocked when an input is unusable
  Client->>API: GET fields, calculations, exceptions
```

## Run it

Docker starts Postgres, the API, and one worker.

```bash
docker compose up --build
```

The API listens on [http://localhost:8000](http://localhost:8000). Interactive docs are at [http://localhost:8000/docs](http://localhost:8000/docs). Readiness is [http://localhost:8000/ready](http://localhost:8000/ready).

Local keys, seeded only because `SEED_DEV_KEYS=true`:

| Role | Key | Can upload and queue work |
| --- | --- | --- |
| admin | `dev-admin-key` | yes |
| analyst | `dev-analyst-key` | yes |
| reviewer | `dev-reviewer-key` | no |
| approver | `dev-approver-key` | no |

These keys are for the compose file. `ENV=production` refuses to seed them and refuses the default pepper.

`LLM_PROVIDER=fake` in compose. The fake provider copies a key-risk sentence when the page contains one, and it never opens a socket. `none` skips the model. `bedrock` and `gemini` are implemented and are not what CI runs.

Walk the synthetic prospectus through the worker. The command below writes a short fictional RHP for Northwind Sensors Limited. It is generated in this repository. It is not a filing.

```bash
python -m ipolens.sample_pdf /tmp/ipolens-sample.pdf

curl -s -X POST http://localhost:8000/v1/deals \
  -H "X-API-Key: dev-analyst-key" \
  -H "Content-Type: application/json" \
  -d '{"name":"Northwind Sensors Limited","issuer_name":"Northwind Sensors Limited","issue_type":"mainboard","confidentiality":"internal","reference_code":"NW-IPO"}'

# Use the id from the response.
curl -s -X POST "http://localhost:8000/v1/deals/DEAL_ID/documents" \
  -H "X-API-Key: dev-analyst-key" \
  -F "file=@/tmp/ipolens-sample.pdf" \
  -F "document_type=rhp" \
  -F "source_owner=Issuer"

# The worker parses, then extracts, then calculates. Poll the parse job, then read the results.
curl -s http://localhost:8000/v1/jobs/JOB_ID -H "X-API-Key: dev-analyst-key"
curl -s http://localhost:8000/v1/documents/DOCUMENT_ID/pages -H "X-API-Key: dev-reviewer-key"
curl -s "http://localhost:8000/v1/deals/DEAL_ID/fields?current_only=true" -H "X-API-Key: dev-reviewer-key"
curl -s "http://localhost:8000/v1/deals/DEAL_ID/calculations?current_only=true" -H "X-API-Key: dev-approver-key"
curl -s http://localhost:8000/v1/deals/DEAL_ID/exceptions -H "X-API-Key: dev-reviewer-key"
curl -s http://localhost:8000/v1/deals/DEAL_ID/audit-events -H "X-API-Key: dev-approver-key"
curl -s http://localhost:8000/v1/policy-packs/sample-institutional -H "X-API-Key: dev-reviewer-key"
```

Uploading `/tmp/ipolens-sample.pdf` a second time returns HTTP 200 with `idempotent_replay: true` and the same parse job id. Queueing extraction again for a checksum that already has a run returns HTTP 200 as well.

An analyst can queue the work without waiting for the automatic follow-up:

```bash
curl -s -X POST "http://localhost:8000/v1/deals/DEAL_ID/documents/DOCUMENT_ID/extract" \
  -H "X-API-Key: dev-analyst-key"
curl -s -X POST "http://localhost:8000/v1/deals/DEAL_ID/calculations" \
  -H "X-API-Key: dev-analyst-key"
```

A document that is not parsed returns 409. A template, a prior note, a policy file, an exposure summary, or `other` returns 400. A reviewer receives 403.

A market snapshot has to say when it was taken:

```bash
curl -s -X POST "http://localhost:8000/v1/deals/DEAL_ID/documents" \
  -H "X-API-Key: dev-analyst-key" \
  -F "file=@/tmp/nse-snapshot.pdf" \
  -F "document_type=exchange_snapshot" \
  -F "source_retrieved_at=2026-10-12T09:30:00+05:30"
```

`document_type` is one of `rhp`, `exchange_snapshot`, `issuer_filing`, `anchor`, `policy`, `public_snapshot`, `exposure_summary`, `template`, `prior_note`, `other`. Templates, prior notes, and `other` are stored and are not evidence. Prior notes are format references.

If a parse ends in `failed`, upload will not start it again. Retry is explicit, and it is audited:

```bash
curl -s -X POST http://localhost:8000/v1/jobs/JOB_ID/retry -H "X-API-Key: dev-analyst-key"
```

### Without compose

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
docker compose up -d db
alembic upgrade head
# export the variables in .env.example, with SEED_DEV_KEYS=true
python -m ipolens.entrypoint api
python -m ipolens.entrypoint worker
```

Tesseract is optional for text PDFs. Scanned pages need the `tesseract` binary (`apt install tesseract-ocr`). The image installs it. Set `OCR_ENABLED=false` to fail scanned pages immediately instead of calling it.

## Field schema `ipo-note-1`

Issue details: price band, lot size, issue size, fresh issue, offer for sale, open and close dates, listing exchanges. Shareholding: pre-issue shares, fresh-issue shares, promoter shares and printed promoter percents, post-issue public shares. Objects of the issue. Three years of restated financials: revenue, EBITDA, EBIT, PAT, net worth, total borrowings, cash, shares outstanding. Credit rating when the document states one. Peer P/E, EV/EBITDA, and P/B. Key risk factors.

Each stored value keeps the canonical number or text, the printed scale, the canonical unit, the source document, the page, character offsets, the verbatim quote, the method (`regex`, `table`, or `llm`), a confidence, and the schema version. Confidence is recorded. It is not a second acceptance test. The citation is.

## Calculations

Formula version `1`. Money results are INR in rupees. Percents and margins are in percent. Debt to equity is a ratio.

| Formula | Definition |
| --- | --- |
| `post_issue_shares` | Pre-issue shares plus fresh-issue shares. An offer for sale does not add shares. |
| `post_issue_mcap_lower`, `post_issue_mcap_upper` | Band price times post-issue shares. |
| `pe_lower`, `pe_upper` | Band price divided by latest restated PAT per post-issue share. |
| `ev_ebitda_lower`, `ev_ebitda_upper` | `(market cap + borrowings - cash) / EBITDA`, using the latest year. |
| `pb_lower`, `pb_upper` | Market cap divided by latest net worth. |
| `ronw` | PAT / net worth, each restated year. |
| `roce` | EBIT / (net worth + borrowings). EBITDA is not a substitute. |
| `debt_equity` | Borrowings / net worth, each year. |
| `ebitda_margin`, `pat_margin` | Numerator / revenue, each year. |
| `revenue_cagr_3y`, `pat_cagr_3y` | Three consecutive year-ends, two intervals. |
| `post_issue_free_float_pct` | Post-issue public shares / post-issue shares. |
| `promoter_dilution_pp` | Printed pre-issue promoter percent minus the printed post-issue percent. |
| `fresh_issue_share_pct` | Fresh-issue amount / issue size. |
| `peer_pe_median`, `peer_ev_ebitda_median`, `peer_pb_median` | Median of the cited peers. An even count averages the two middle values. |
| `pe_premium_to_peer_median_lower`, `pe_premium_to_peer_median_upper` | Issuer P/E / peer median, minus one, in percent. |

A blocked result has a null number and a reason such as `missing input`, `unverified input`, `conflict on input`, `division by zero`, `negative denominator`, or a start value that is not positive. The formulas and the blocked cases are covered by unit tests with hand-computed expected values.

## Sample institutional policy

The pack is `src/ipolens/policies/sample_institutional.json`. It is also the shape of a `policy_packs` row. Thresholds live in the document, not in the rule id.

| Rule id | What it will compare, in a later milestone |
| --- | --- |
| `RATING_FLOOR` | Credit rating at least the configured floor and outlook. The sample uses BBB- and stable. |
| `POST_ISSUE_MCAP_MIN` | Post-issue market cap at the lower band, at least the configured amount. |
| `PROFITABILITY_YEARS` | PAT positive in at least the configured number of years. |
| `FREE_FLOAT_MIN_PCT` | Post-issue free float at least the configured percent. |
| `HOLDING_LIMIT_PCT` | A single holding below the configured percent of post-issue capital. |
| `GROUP_CONCENTRATION_MAX` | Allotment to one group or industry within the configured amount. |
| `STOP_LOSS_PCT` | Drawdown from the acquisition price within the configured percent. |

Holding, group allotment, and drawdown are named in the pack. This release does not calculate them and does not evaluate any rule.

## Tests

Pytest talks to Postgres. It creates a database named `<your database>_test`, so it does not wipe the compose database.

```bash
docker compose up -d db
pip install -e ".[dev]"
pytest
ruff check .
ruff format --check .
```

GitHub Actions runs the same lint and the same tests against a Postgres 16 service, with `LLM_PROVIDER=fake`. The integration test builds a small synthetic PDF in memory. It does not read a real RHP.

## Configuration

See `.env.example`.

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | Postgres URL. `postgres://` is rewritten to the psycopg driver. |
| `STORAGE_BACKEND` | `local` or `s3`. |
| `STORAGE_LOCAL_PATH` | Directory for local blobs. |
| `S3_ENDPOINT_URL`, `S3_BUCKET`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | Any S3-compatible store. Leave them unset on local disk. |
| `API_KEY_PEPPER` | HMAC pepper for API-key hashes. Required to change in production. |
| `SEED_DEV_KEYS`, `DEV_API_KEYS` | Local keys. Must be off in production. |
| `JOB_MAX_ATTEMPTS`, `JOB_BACKOFF_SECONDS`, `JOB_VISIBILITY_TIMEOUT_SECONDS` | Retry and crash recovery. |
| `OCR_ENABLED` | Turn the OCR engine off without removing the interface. |
| `LLM_PROVIDER` | `fake` (offline, used by tests), `none` (skip the model), `bedrock`, or `gemini`. The code default is `none`. |
| `LLM_PROMPT_TOKEN_BUDGET` | Token budget for one model call. Default 8000. A long prospectus is split into section windows. The deterministic extractors are not limited by it. |
| `BEDROCK_REGION`, `BEDROCK_MODEL_ID` | Used only when the provider is `bedrock`. A missing model id fails the job before any call. |
| `GEMINI_MODEL`, `GEMINI_API_KEY` | Used only when the provider is `gemini`. A missing key fails the job before any request. |
| `MAX_UPLOAD_BYTES` | Upload cap. Default 100 MB. |
| `IPOLENS_SKIP_MIGRATIONS` | Test-only. The app lifespan skips migrate when this is `1`. |

## Where the design is written down

[docs/DECISIONS.md](docs/DECISIONS.md) records each choice and the trade-off in plain language.

## What is deliberately not in this PR

- The sample institutional policy is not evaluated. Milestone 3 runs the rules.
- Confidentiality levels are stored and not enforced.
- There is no rate limiting.
- OpenTelemetry stays off. FastAPI's built-in telemetry is disabled because it does not match the installed package.
- Bedrock and Gemini transports exist. CI uses the fake provider only. Those transports are not called against a live service here.
- A human correction workflow is not built. Disagreeing sources raise an exception and wait.
- Excel and the IC note are not rendered. `render_outputs` fails closed.
- RoCE needs a cited EBIT. Free float needs cited public shares. Fresh-issue share count is a cited field, not amount divided by price. A printed percent that does not match the share count is stored as printed and is not auto-reconciled.
- A fact that matches neither a known heading nor the group's keywords is left missing. The model is not shown the rest of the prospectus to compensate.
- The Bedrock transport speaks the Anthropic messages API only.

Patterns for health checks, environment configuration, Docker, and CI come from the same author's FactScope service. The page-citation idea comes from SpecGuard. This repository is new code. FactScope is AGPL, so its source was not copied.
