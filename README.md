# Zellovest

**Procurement intelligence that connects what a company buys, what it uses, and what its contracts promise.**

Zellovest helps procurement teams at mid-market companies understand and control software and vendor spending. It connects card transactions, application usage, contracts, invoices, purchase orders, and vendor documents into one view of each vendor. Teams can identify waste, investigate billing issues, prepare for renewals, and ask questions with evidence behind the answers.

## The problem and its business impact

Procurement information is scattered across finance tools, identity systems, cloud drives, and spreadsheets. A payment can look reasonable in isolation while duplicating an existing subscription, paying for inactive users, or violating a contract amendment. Finding these connections manually takes time, and renewal deadlines can pass before anyone acts.

| Company problem | How Zellovest addresses it | Intended business impact |
| --- | --- | --- |
| Employees buy software outside procurement | Detect recurring SaaS purchases in Ramp transactions and find overlap with approved tools | Reduce duplicate subscriptions and unmanaged spending |
| Companies renew more licenses than they need | Use Okta activity to identify inactive seats and forecast renewal demand | Reduce unused licenses while accounting for the cost of buying extra seats later |
| Invoices differ from agreed commercial terms | Compare invoice lines with applicable contract versions and purchase orders | Identify overcharges and contract compliance issues |
| Renewal dates and clauses are buried in documents | Extract notice periods and renewal terms; prepare reminders and negotiation briefs | Give buyers time and evidence to negotiate |
| Investigations require searching several systems | Combine vendor records with document search and an Ask AI assistant | Reduce manual research and make findings traceable |

For example, an invoice charging $140 for each of 100 seats against an applicable $120 contract rate represents a $2,000 discrepancy to investigate. Zellovest connects the calculation to the relevant terms so procurement can review the evidence and decide what to do. Identified opportunities remain potential savings until verified.

## System design

```mermaid
flowchart LR
    Sources["Ramp / Okta / Google Drive"] --> Ingestion["Ingestion API"]
    UI["Next.js web app"] --> Ingestion
    Ingestion --> Queue["Redis + Celery queues"]
    Queue --> Workers["Integration, document and analytics workers"]
    Workers --> DB[(PostgreSQL)]
    Workers --> Files[(GCS)]
    Workers --> Search[(Qdrant)]
    UI --> Core["Procurement Core API"]
    Core --> DB
    UI --> Agent["Agentic Reasoning API"]
    Agent --> MCP["Three MCP servers"]
    MCP --> DB
    MCP --> Files
    MCP --> Search
    MCP --> Actions["External systems and workflows"]
```

The backend has three FastAPI services: **ingestion-api** handles integrations and uploads; **procurement-core** manages vendor records, analytics, and workflows; **agentic-reasoning** coordinates Ask AI, investigations, and negotiation preparation. Celery workers process slow jobs, while Celery Beat schedules recurring work.

**Document flow:** Drive imports or manual uploads place files in Google Cloud Storage (GCS). Workers extract text and tables, classify documents, map business fields, and verify results, with human review when needed. Structured records go to PostgreSQL; document passages and their source metadata are indexed in Qdrant for search.

**Question flow:** Ask AI plans the request and calls three Model Context Protocol (MCP) servers: **Procurement Intelligence** for structured facts and calculations, **Document Knowledge** for passages and provenance, and **External Systems & Actions** for controlled workflows. It combines the results into an answer with citations and data gaps, with progress streamed to the browser using Server-Sent Events (SSE).

**Forecasting flow:** Okta activity becomes raw, cleaned, and model-ready features in BigQuery. Vertex AI runs LightGBM training and calibration; approved model artifacts are stored in GCS and loaded by Celery for batch forecasts. A deterministic optimizer balances unused-seat costs against extra-seat penalties to recommend a renewal commitment.

## Technologies

| Layer | Technologies and purpose |
| --- | --- |
| Web application | Next.js, React, TypeScript; procurement screens, conversational UI, and PDF evidence review |
| APIs | Python 3.11+, FastAPI, Pydantic; validated request and response contracts |
| Operational data | PostgreSQL 16, SQLAlchemy, Alembic; vendor relationships, versioned terms, workflow state, and schema migrations |
| Background processing | Celery, Celery Beat, Redis; separate ingestion, document, and analytics queues |
| Document processing | PyMuPDF, pdfplumber, Google Cloud Document AI, GCS; digital PDF parsing, OCR, and file/artifact storage |
| AI and tool access | Groq for extraction and reasoning, Jev (TypeSafe AI) for typed probabilistic decisions, MCP for scoped tools; configurable OpenAI/Anthropic answer providers |
| Retrieval | Qdrant, Voyage dense embeddings, FastEmbed sparse embeddings; hybrid document retrieval and separate software capability matching |
| Forecasting | LightGBM, scikit-learn, pandas, BigQuery, Vertex AI; usage features, calibrated retention predictions, training, and evaluation |
| Delivery and visibility | Docker Compose, Traefik, GitHub Actions, structlog, optional Langfuse; reproducible services, HTTPS ingress, image delivery, structured logs, and AI tracing |

## Why the system is designed this way

1. **Dedicated deployment per company.** Customer databases, files, and search indexes stay within an isolated deployment. This supports privacy and customer-specific operations, at the cost of more infrastructure per customer. The PRD targets 500–1,000 active users per instance; this is a capacity target requiring load validation.
2. **A small number of services.** Ingestion, operational workflows, and AI reasoning have different workloads and failure modes. Separate APIs and workers allow independent scaling, while shared Python models and a shared operational database keep development manageable. Schema changes still require coordination.
3. **Asynchronous processing.** Files live in object storage and queues carry references rather than document bytes. Separate queues, retries, and sync checkpoints keep long extraction and analytics jobs off the request path and help control duplicate processing.
4. **Extract once, calculate with rules.** Digital PDFs use Python parsers; scanned documents use cloud OCR. Extracted commercial terms are persisted and versioned so invoices can be checked against the terms effective at that time. Financial calculations use deterministic rules and decimal arithmetic; AI handles interpretation and investigation.
5. **Evidence accompanies answers.** Hybrid retrieval combines semantic meaning with keyword matching. Document, page, confidence, and available layout coordinates support source inspection. Document search and software capability matching use separate collections because they answer different questions.
6. **Tools enforce authority.** The agent uses narrowly scoped MCP tools with verified deployment and user context. Tool calls are audited, uncertain extractions can enter human review, and consequential actions require explicit human confirmation tied to the proposed operation and parameters.

## Run locally

Use Docker Desktop. Create `backend/.env` from [the example configuration](backend/.env.example), then configure authentication secrets, the GCP credential file and buckets, and provider keys for the features you want to use. Set OAuth callback URLs for your local services. Cloud integrations require their corresponding accounts and permissions.

```powershell
cd backend
docker compose --parallel 1 -f docker-compose.develop.yml up --build -d
```

The development app opens at [localhost:3001](http://localhost:3001). Database migrations run automatically. Configure `INITIAL_ADMIN_EMAIL` and SMTP settings in `backend/.env`; the login page then offers first-time setup and emails a short-lived, single-use link to that address. The recipient creates their own password. After the first non-demo account is created, initial setup closes and existing member invitations are used for onboarding teammates.

Additional members join through invitations. The production Compose configuration uses published images and Traefik; use the development file above when building locally.

## Public demo

The demo runs as a separate single-tenant deployment with its own database,
Redis, search index, signing keys, and fictional data. Visitors click **Explore
the demo** without entering credentials. Each visitor has a separate session
and conversation history; the sample procurement records are shared and reset
approximately every 24 hours. A reset ends active demo sessions. External
connections and file uploads are disabled. The two sample documents can be
viewed without a cloud storage account. Spend alerts and seat forecasts are
provided as sample results; new cloud scans and model runs are disabled.

On the VM, start the production Traefik service first and verify that its
`zellovest-proxy` Docker network exists. Point the DNS A record for
`demo.zellovest.site` at the VM's public IPv4 address, and allow inbound TCP
ports 80 and 443 in the cloud and host firewalls. Traefik uses port 80 to
obtain the HTTPS certificate.

From `backend/`, create a demo-only environment file with fresh secrets:

```bash
python3 - <<'PY'
import base64
import secrets
from pathlib import Path

path = Path('.env.demo')
if path.exists():
    raise SystemExit('.env.demo already exists; keep its existing secrets')
values = {
    'DEMO_JWT_SECRET_KEY': secrets.token_urlsafe(48),
    'DEMO_CREDENTIALS_ENCRYPTION_KEY': base64.b64encode(secrets.token_bytes(32)).decode(),
    'DEMO_MCP_SERVICE_TOKEN': secrets.token_urlsafe(48),
    'DEMO_MCP_CONFIRMATION_SECRET': secrets.token_urlsafe(48),
}
path.write_text(''.join(f'{key}={value}\n' for key, value in values.items()))
path.chmod(0o600)
PY
docker compose --env-file .env.demo -f docker-compose.demo.yml up --build -d
```

Open `https://demo.zellovest.site` after DNS resolves and Traefik has issued
the certificate. On the VM itself, `http://localhost:3002` is also available.
The demo gateway trusts forwarded client addresses from the `traefik` container
on the shared proxy network so its rate limits apply per visitor. Nginx resolves
that container's address at startup; if Traefik is recreated with a different
address, restart the demo gateway. If a CDN or load balancer sits in front of
Traefik, configure Traefik to trust forwarded headers only from that proxy so
the gateway receives the visitor's address:

```bash
docker compose --env-file .env.demo -f docker-compose.demo.yml restart gateway
```

Run the public demo with its own cloud
identity that cannot access developer or customer resources, and block access
to host cloud credentials from the containers. Use separate, restricted demo-provider
credentials if AI answers are desired: add `DEMO_GROQ_API_KEY` or
`DEMO_OPENAI_API_KEY` to `.env.demo`, set a provider spending limit, and
recreate the demo containers. AI and document search depend on their provider
and index configuration; no developer credentials or real integrations are
copied into the demo. The demo must remain isolated from all real data and
must not be used to collect private visitor information.

To reset the shared sample data immediately, run:

```bash
docker compose --env-file .env.demo -f docker-compose.demo.yml run --rm demo-seed python /app/scripts/seed_demo.py --reset
```

The reset script checks the demo mode, database name, database role, and
absence of real users before deleting data. The public demo endpoint is
disabled in normal deployments. To link to a hosted demo from the regular
login page, set `NEXT_PUBLIC_DEMO_URL` when building that frontend image.

## Further reading

- [PRD](PRD.md): product vision, business rules, and full feature scope.
- [Module map](MODULES.md) and [backend services](backend/services/README.md): responsibilities and service layout.
- [Document processing flow](docs/google-drive-document-processing-flow.md): ingestion through extraction and verification.
- [RAG operations](docs/rag-operations.md) and [retrieval benchmark](docs/rag-benchmark.md): indexing, retrieval, and quality evaluation.
- [Forecasting and delivery](backend/services/workers/README.md): model lifecycle and deployment configuration.
