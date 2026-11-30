# Saidia Logistics Claims

Saidia is a deployed claims intake and review system for **NorthStar Parcel**, a fictional carrier serving France and Germany. It validates delivery reports, calculates filing deadlines from versioned policies, prepares evidence, and hands each case to a human reviewer in Jira.

[Try the live demo](https://smartdocassistant-ibk4wvbdysw7fqkfpkxb7q.streamlit.app/) · [Evaluation record](docs/EVALUATION.md)

The demo accepts reports for lost, damaged, late, partially missing, and delivered-but-not-received parcels. A human reviewer owns the final claim decision. Use fictional data in the public demo.

## Architecture

```mermaid
flowchart LR
    Form["Streamlit intake"] -->|"Authenticated HTTPS"| API["FastAPI on Azure Container Apps"]
    API --> DB[("Supabase PostgreSQL and pgvector")]
    API --> Blob[("Private Azure Blob Storage")]
    API --> OCR["Azure Document Intelligence"]
    DB --> Rules["Policy rules and evidence checks"]
    API --> Rules
    Rules --> LLM["OpenAI explanation"]
    LLM -->|"Explanation"| API
    API -->|"Prepared case"| Make["Make webhook"]
    Blob -->|"Expiring attachment links"| Make
    Make --> Jira["Jira review queue"]
    Make -->|"Jira result"| API
    API -->|"Case reference and result"| Form
```

The FastAPI container runs in **Azure Germany West Central**. The Streamlit form hides after a valid submission and displays a waiting state until Azure confirms the result. A duplicate response shows the existing case reference. An unconfirmed response asks the user to check their case before trying again.

## Engineering decisions

- **Deterministic policy assessment.** Python matches the carrier policy by complaint type and country, then calculates the deadline and identifies missing evidence using structured rules. OpenAI explains the assessment using retrieved policy passages and case facts. PostgreSQL stores the case and rules, and pgvector holds 768-dimensional embeddings generated with `all-mpnet-base-v2`.
- **Private evidence and receipt review.** Originals go to Azure Blob Storage. The container uses a managed identity to write files and create one-hour, read-only links that Make can use to attach files in Jira. Azure Document Intelligence extracts receipt totals for review. Saidia flags a difference when it can compare unambiguous EUR amounts. Unclear currency, unreadable files, and receipts outside the OCR limits go to human review.
- **Duplicate protection at intake and handoff.** PostgreSQL enforces one active case per normalized carrier and tracking-number pair, including when requests arrive concurrently. FastAPI returns HTTP 409 for an active duplicate. Make uses a normalized shipment key to choose its new-case or duplicate route before Jira creation.
- **Read-only case Q&A.** The assistant can inspect submitted facts, search indexed text evidence, read policy results, or check the Make/Jira response. Streamlit shows the tools and sources used in each answer. Damage photos remain available for human inspection.

## Verification

| Check | Observed result |
| --- | --- |
| Python test suite | 70 tests passed |
| Deterministic policy evaluation | 5 of 5 cases passed, covering timely filing, late filing, missing evidence, and unsupported carriers |
| Hosted Azure API | The health endpoint responded, unauthenticated submissions were rejected, and a synthetic 50 MiB evidence payload reached API validation |
| Hosted evidence and Jira handoff | A synthetic claim stored its attachment in private Azure Blob Storage, completed analysis, and returned a Jira issue through Make |
| Streamlit submission | A local UI test held the API response open and verified that the form disappeared and reruns sent one request |
| Read-only case Q&A | In a five-question evaluation on one fictional case, 5 of 5 selected the expected first tool and 4 of 5 passed the strict grounding rubric |

The Q&A evaluation caught an answer that referred to a nonexistent image. The empty-evidence tool result now distinguishes between an absent upload and an upload with no searchable text. See the [evaluation record](docs/EVALUATION.md), [policy results](evaluations/results/core_results.json), and [Q&A observations](evaluations/results/live_case_assistant_results.json) for fixtures and limitations. The Q&A figures describe a small evaluation, and the hosted checks describe specific demo paths.

## Run locally

Use Python 3.11 or later and PostgreSQL with the `vector` extension. Apply the [SQL migrations](migrations/) in numerical order. Configure `DATABASE_URL` for the database and `OPENAI_API_KEY` for the explanation and Q&A features.

```bash
python3 -m pip install -r requirements-api.txt
python3 index_policies.py
python3 -m streamlit run saidia_app.py
```

To exercise the API directly, set `SAIDIA_API_TOKEN` in the environment and start it in a separate terminal.

```bash
python3 -m uvicorn saidia_api:app --host 127.0.0.1
```

- `GET /healthz` checks service availability.
- `POST /claims` accepts an authenticated JSON submission and returns its case reference, processing status, and Jira key when available. Send `Authorization: Bearer <token>`. Each attachment has a file name, base64 content, and an optional proof-of-value flag. See the [request schema](saidia_api.py) and [API tests](tests/test_saidia_api.py).
- Set `SAIDIA_CLAIM_API_URL` to the HTTPS API URL and `SAIDIA_API_TOKEN` to the matching token in Streamlit secrets to route the form through the hosted API.

### Hosted integrations

| Component | Runtime configuration |
| --- | --- |
| API image | Build with `docker build --platform linux/amd64 -f Dockerfile.api -t saidia-api .`. The container listens on port 8080. Configure the database, OpenAI key, and API token through runtime secrets. |
| Azure Blob Storage | Set `AZURE_EVIDENCE_STORAGE_URL` and, for a user-assigned identity, `AZURE_CLIENT_ID`. Grant Storage Blob Data Contributor on the private `customer-evidence` container and Storage Blob Delegator on the storage account. |
| Azure Document Intelligence | Set `AZURE_RECEIPT_OCR_ENDPOINT` and `ENABLE_RECEIPT_OCR=true`. Grant the workload identity Cognitive Services User on the OCR resource. The free-tier path handles JPEG, PNG, and readable single-page PDFs up to 4 MB. |
| Make and Jira | Set `MAKE_WEBHOOK_URL` and `ENABLE_CUSTOMER_CASE_HANDOFF=true`. Route on `case.tracking_number_key`, attach the supplied files, and return the Jira issue key. The Jira description can include `case.receipt_review_summary`. See the [webhook contract](case_handoff.py). |

Local deployments without Azure Blob Storage use S3 for file uploads and need AWS credentials for that path. The same credentials can support legacy S3 evidence references and the optional Textract fallback if they have the relevant permissions. Keep credentials in environment variables or your deployment's secrets manager.

### Reproduce the local checks

```bash
python3 -m pytest -q
python3 evaluations/run_core_evaluation.py
```

## Demo scope

Saidia uses fictional policies for one carrier. A case relies on submitted tracking facts, and the public demo uses the submitter’s current case context for Q&A. The submission request waits for processing and Jira handoff, so slow external services can delay confirmation.

[System walkthrough](docs/LEARNING_GUIDE.md)

Licensed under [Creative Commons Attribution-NonCommercial-NoDerivatives 4.0 International](https://creativecommons.org/licenses/by-nc-nd/4.0/).
