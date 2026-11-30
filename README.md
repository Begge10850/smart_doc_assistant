# Saidia Logistics Claims

Saidia is an internal claims assistant for NorthStar Parcel. It turns a customer delivery report into a structured case, applies versioned policy rules, explains the assessment in plain language, and creates a Jira ticket for human review.

[Open the live application](https://smartdocassistant-ibk4wvbdysw7fqkfpkxb7q.streamlit.app/)

NorthStar Parcel and its policies are fictional. Saidia supports operational review only. It does not approve or deny claims, assign liability, or authorize refunds.

## What the system does

- Presents conditional forms for damaged, lost, late, partial-loss, delivered-but-not-received, and other delivery problems.
- Accepts incomplete submissions and identifies the evidence still required by the matching policy.
- Stores original uploads privately in Amazon S3 and keeps evidence metadata in PostgreSQL.
- Preserves images for human inspection. The application does not use computer vision or infer their contents.
- Extracts and indexes supported text documents when they are supplied, making their text searchable during case Q&A.
- Calculates filing deadlines and evidence completeness with deterministic Python and PostgreSQL logic.
- Retrieves relevant policy passages with semantic search and uses an LLM to explain verified results in plain language.
- Sends new cases and temporary evidence links to Make, which creates a Jira issue and attaches the evidence.
- Returns the Jira issue details to Streamlit and demonstrates grounded, read-only case Q&A.
- Detects an existing active case before another Jira issue is created and returns its case reference to the customer.

## How a claim moves through Saidia

1. A customer selects a delivery problem and submits the relevant case details and any available evidence.
2. Saidia creates the case in PostgreSQL and stores uploaded files in a private S3 bucket.
3. Structured policy logic matches the NorthStar policy by problem type and country, calculates the filing deadline, and compares required evidence with the customer's declaration.
4. Policy embeddings stored with pgvector retrieve relevant passages for the explanation and later Q&A.
5. Saidia sends the prepared case to a Make webhook. Make checks the shared normalized tracking key before entering the new-case route.
6. For a new claim, Make creates the Jira issue, transfers the evidence attachments, stores the Jira key, and returns the result to Streamlit.
7. For a duplicate, Make stops before Jira creation and returns the existing case reference.
8. An employee reviews the case and makes every final decision.

## Architecture

```mermaid
flowchart LR
    A[Customer form] --> B[(PostgreSQL case facts)]
    A --> C[Supporting evidence]
    C --> D{Evidence type}
    D -->|Digital document| E[Native text extraction]
    D -->|Scanned text| F[Vision transcription]
    D -->|Damage photograph| G[Private S3 storage<br/>human inspection]
    E --> H[768-dimensional embeddings]
    F --> H
    H --> I[(pgvector document chunks)]
    B --> J[Read-only case assistant]
    I --> J
    K[(Structured carrier policies)] --> L[Deterministic checks]
    L --> J
    J --> M[Grounded answer<br/>with tool activity and sources]
    B --> N[Make webhook]
    L --> N
    C --> N
    N --> O[Jira review ticket]
    O --> P[Final human decision]
```

| Layer | Technology | Responsibility |
| --- | --- | --- |
| Customer and reviewer interface | Python, Streamlit | Conditional intake, progress states, results, duplicate response, and case Q&A |
| Relational data and constraints | PostgreSQL on Supabase | Cases, evidence metadata, policies, workflow results, transactions, and active-shipment uniqueness |
| Semantic retrieval | pgvector, `all-mpnet-base-v2` | 768-dimensional embeddings and similarity search over policy text and supported text evidence |
| Grounded language layer | OpenAI API | Plain-language policy explanations and concise case answers based on supplied context |
| Evidence storage | Private Amazon S3 | Original file storage and short-lived download links for the Jira handoff |
| Workflow automation | Make | Duplicate routing, Jira creation, attachment transfer, result recording, and webhook responses |
| Review queue | Jira | Operational ticket, case details, policy assessment, evidence status, attachments, and human ownership |

### Read-only case-assistant tools

The case Q&A does not receive every available value automatically. It must choose
from four narrow tools:

| Tool | Reads |
| --- | --- |
| `inspect_case` | Customer form facts and evidence-file inventory |
| `search_case_evidence` | Relevant text from receipts, invoices, and other supporting documents |
| `inspect_policy_assessment` | Deterministic policy, deadline, and missing-evidence results |
| `inspect_workflow_status` | Allow-listed Make and Jira receipt fields |

Vision is evidence-preparation infrastructure, not a free agent tool. It may
transcribe a scanned textual document, while damage photographs remain unchanged
for a human reviewer.

The interface displays the selected tools and concise source labels after each
answer. This makes it possible to see whether the answer came from the customer
form, a supporting document, the structured policy assessment, or the stored
Make/Jira receipt.

PostgreSQL was chosen because the workflow needs relational integrity, transactions, and database constraints, not only flexible object storage. pgvector keeps semantic retrieval beside the case and policy data instead of adding a separate vector database. The sentence-transformer model provides reproducible local embeddings suited to a small, focused policy library. The LLM is used only where language is useful. Authoritative deadlines, evidence requirements, and duplicate constraints remain deterministic.

## Reliability and safety controls

### Duplicate protection

The application and Make use the same `tracking_number_key`. Make checks that key before routing, sends `Exists = false` to the new-case path, and sends `Exists = true` to the duplicate response. The duplicate route terminates before Jira.

Migration `008_shipment_duplicate_lookup.sql` adds the database-level safeguard: only one active case may exist for a normalized carrier and tracking-number pair. This protects the workflow when requests arrive close together and an application-only check is not enough.

Make Data Store module 26 writes the processed record only after Jira creation and includes the Jira issue key. Older records keyed by event ID are legacy data and must not be treated as shipment lookup records.

### Evidence handling

- Original files remain private in S3.
- Make receives time-limited download links only for attachment transfer.
- Images remain unchanged and are reserved for human inspection.
- File declarations are compared with policy requirements, but a declaration is not treated as proof that an image or document says something.
- Claims can proceed with missing evidence so a reviewer can request it.

### Decision boundary

Structured rules are authoritative for policy matching, deadlines, and evidence requirements. Retrieval supplies relevant context to the LLM, but the model does not make the claim decision. A human reviewer always retains final authority.

## Local setup

### Requirements

- Python 3.11 or later
- PostgreSQL with the `vector` extension
- A private S3 bucket
- An OpenAI API key
- A Make webhook connected to Jira

Install the Python dependencies:

```bash
python3 -m pip install -r requirements.txt
```

Provide secrets through environment variables or Streamlit secrets. Do not commit real credentials.

```toml
DATABASE_URL = "postgresql://..."

[aws]
AWS_ACCESS_KEY_ID = "..."
AWS_SECRET_ACCESS_KEY = "..."

[openai]
OPENAI_API_KEY = "..."

[make]
WEBHOOK_URL = "https://hook.eu1.make.com/..."
ENABLE_CUSTOMER_CASE_HANDOFF = true
```

Receipt extraction is opt-in. Set the top-level environment variable (or
top-level Streamlit secret) `ENABLE_RECEIPT_OCR = "true"` and grant the app
identity `textract:AnalyzeExpense` in Frankfurt (`eu-central-1`). Mark receipts
and invoices using their dedicated upload field. Eligible JPEG, PNG and
single-page PDFs are processed as image bytes. Originals stay in the configured
private evidence store. Oversized, unreadable or multi-page files go to human review.
Receipt totals are suggestions, and the reviewer still checks the currency,
relevant line items and supporting document.

### Run the claim API locally

Install `requirements-api.txt`, set `SAIDIA_API_TOKEN` to a private
server-to-server token, and run `uvicorn saidia_api:app --host 127.0.0.1`.
`GET /healthz` checks the HTTP service. Send JSON to `POST /claims` with
`Authorization: Bearer <token>`. Supply `claimant_role`, `tracking_number`,
`country`, `complaint_type`, `customer_email`, `complaint_details` and any
applicable `declared_value`. Attachments carry `name`, `content_base64` and
the optional `proof_of_value` flag. Use the existing app environment variables
for database, S3, analysis and Make.

The API returns the case reference, processing status and any confirmed Jira
key. A duplicate active shipment returns HTTP 409. The local endpoint waits
for processing to complete. Streamlit still uses its existing background
worker. A production rollout needs a decision on durable background work and
an upload path sized for the selected AWS host's request limit.

Build the API container with `docker build -f Dockerfile.api -t saidia-api .`.
It serves `GET /healthz` on port 8080. Supply the database URL and API token at
runtime. For the complete workflow, also configure the OpenAI key, Make webhook
and feature flags. On AWS, give the workload role access to read and write
private case evidence in S3 and to call Textract in Frankfurt when OCR is enabled.
The build context excludes local configuration and credentials.

Set `AZURE_EVIDENCE_STORAGE_URL` to the Blob service URL to store new claim
evidence in the private `customer-evidence` container. Set `AZURE_CLIENT_ID`
for a user-assigned managed identity. The identity needs Storage Blob Data
Contributor on the container and Storage Blob Delegator on the account so
Make can download individual files through expiring links. Existing S3
references still use the S3 download path. Set `ENABLE_RECEIPT_OCR=true`
and `AZURE_RECEIPT_OCR_ENDPOINT` to use Azure Document Intelligence for receipts.
Grant the workload identity Cognitive Services User on the Document Intelligence
resource. The Azure free-tier OCR path accepts JPEG, PNG, and readable single-page
PDF files up to 4 MB. Other receipts remain available for human review.
Deployments without the Azure OCR endpoint continue to use Textract when OCR is enabled.

For the Streamlit form to submit to the hosted API, set
`SAIDIA_CLAIM_API_URL` and the matching `SAIDIA_API_TOKEN` in Streamlit secrets.
The form waits for the API to finish the claim before confirming submission.
Configure the live integrations and verify a synthetic claim before enabling
the remote route.

The Make request includes receipt results in
`case.grounded_case_analysis.receipt_extractions` and a ready-to-display
`case.receipt_review_summary`. In Make, map the summary into the Jira
description next to `case.declared_value`. Verify with synthetic evidence
before enabling on the public app. Review costs per processed page before
running live requests.

Apply the SQL migrations in `migrations/` in numerical order, then index the policy library and start Streamlit:

```bash
python3 index_policies.py
python3 -m streamlit run saidia_app.py
```

The default Q&A model can be changed with `OPENAI_QA_MODEL`. The application defaults to `gpt-5.6-sol` when no override is provided.

## Make scenario contract

The current new-claim scenario follows this order:

```text
Webhook 2
  -> Data Store 7: check tracking_number_key
  -> Router 8
      -> new claim: Jira 16 -> attachments 20/23/24/25 -> Data Store 26 -> Webhook 40
      -> duplicate: Webhook 30 and stop
```

The incoming payload includes `case.tracking_number_key`. Both Data Store modules 7 and 26 must map their key directly to that field. The successful response returns the Jira result and case assessment. The duplicate response returns the exact customer message and, when available, the existing case reference.

## Tests

Run the automated suite with:

```bash
python3 -m pytest -q
python3 evaluations/run_core_evaluation.py
```

The latest local verification recorded **55 passing automated tests**. The
five-case deterministic evaluation initially passed 3/5 and exposed a date-label
mapping defect. After the repair and regression test, it passed 5/5. See
`docs/EVALUATION.md` and `evaluations/results/core_results.json`.

The measured core business-rule and handoff modules have **81% statement
coverage**. This deliberately scoped figure covers `customer_intake`,
`incident_case`, `policy_store`, `embedding_config`, and `case_handoff`; it is
not presented as coverage of the entire Streamlit application.

Those results cover local code and deterministic policy behaviour. The separate
small live evaluation below measures five model answers and one external smoke
test; neither result proves production reliability.

A read-only check of the configured PostgreSQL database confirmed all expected
tables and `vector(768)` columns. It did not change data or replace a fresh-database
migration test.

A deliberately small live evaluation ran five saved questions once against one
fictional deployed case. First-tool selection and displayed source traces were
correct in 5/5 questions; 4/5 answers met the strict grounding rubric; and the
single payout question preserved human decision authority. The failed answer
referred to an image when no evidence file existed. That failure was retained,
corrected in the empty-evidence tool output, and covered by a regression test.
Median observed answer latency was 9.672 seconds. These figures describe five
runs, not production accuracy. See `docs/EVALUATION.md` and
`evaluations/results/live_case_assistant_results.json`.

Production smoke testing should confirm two paths with a new tracking number:

1. The first submission creates one Jira issue, transfers its evidence, records the Jira key, and returns the result.
2. A second submission using the same normalized tracking key returns the duplicate message and original case reference without creating another Jira issue.

## Current scope

- Carrier: fictional NorthStar Parcel
- Countries: France and Germany
- Interface: Streamlit web application
- Human review: mandatory for every claim
- Image understanding: not implemented
- External tracking verification: not implemented
- Employee authentication and role-based access: not implemented; the current
  case Q&A is a portfolio demonstration using the submitter's current case context

## Learning documentation

- `docs/LEARNING_GUIDE.md` explains the system from the beginning in plain language.
- `docs/EVALUATION.md` explains what was measured and what was not.
- `docs/IMPLEMENTATION_LOG.md` records the focused portfolio update.

## License

This project is licensed under the Creative Commons Attribution-NonCommercial-NoDerivatives 4.0 International license. See [LICENSE](LICENSE).
