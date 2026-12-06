# Financial Compliance Review Platform — Staff/Principal Engineering Edition

A portfolio-grade **reference implementation** for policy-grounded financial-compliance review.
It demonstrates an explicit multi-agent workflow, durable human-in-the-loop (HITL), PostgreSQL +
pgvector retrieval, tenant-aware persistence, RBAC, guardrails, auditability, background ingestion,
and operational design.

## Architecture at a glance

```mermaid
flowchart TB
  Client --> API[FastAPI edge]
  API --> Auth[JWT identity + permission policy]
  Auth --> App[Application service / use case]
  App --> PG[(PostgreSQL)]
  App --> Graph[LangGraph orchestrator]
  Graph --> Planner[Planner]
  Planner --> Supervisor[Supervisor / bounded dispatch]
  Supervisor --> Perf[Performance specialist]
  Supervisor --> Risk[Risk specialist]
  Supervisor --> Fees[Fees specialist]
  Supervisor --> Policy[Policy research specialist]
  Perf --> Eval[Evidence evaluator]
  Risk --> Eval
  Fees --> Eval
  Policy --> Eval
  Eval --> Guard[Schema + evidence + tenant guardrails]
  Guard --> HITL[Durable interrupt / reviewer handoff]
  HITL --> Audit[Audit + decision persistence]
  Graph --> Tool[Allowlisted retrieval tools]
  Tool --> PG
  API --> Redis[Redis]
  Redis --> Celery[Celery workers / ingestion]
  Celery --> PG
```

## Design patterns
- **Hexagonal architecture / ports & adapters:** interfaces isolate application logic from SQLAlchemy,
  model providers, and retrieval implementations.
- **Repository:** persistence queries are centralized and tenant-scoped.
- **Unit of Work:** transaction boundaries are explicit; do not hold a DB transaction open while
  waiting for a model or human.
- **Strategy:** vector, keyword, and fallback retrieval are swappable.
- **Factory:** graph and runtime construction are centralized.
- **Command:** review creation and reviewer decisions are validated commands.
- **Supervisor / specialist handoff:** the supervisor dispatches bounded tasks to narrowly scoped
  agents; the graph owns routing, retries, and terminal states.
- **Policy-as-code:** permissions and state transitions are deterministic code, never model output.

## HITL lifecycle
1. Create review and commit it.
2. Run retrieval → planning → specialist work → evaluation → guardrails.
3. LangGraph `interrupt()` pauses with a reviewer packet; PostgreSQL checkpoint preserves state.
4. Reviewer endpoint verifies tenant, permission, review status, and separation-of-duties.
5. Resume the same `thread_id` with a constrained decision command.
6. Persist outcome and append an audit event.

**Important:** never expose an endpoint that resumes arbitrary graph threads. Resolve the review by
tenant first, authorize the reviewer, then resume the exact server-derived thread ID.

## Local development
```bash
cp .env.example .env
docker compose up --build -d
docker compose exec api alembic upgrade head
docker compose exec api pytest
```
The compose stack is for local development. Production needs managed PostgreSQL/Redis, OIDC/JWKS,
secret management, TLS, network policies, backups/PITR, telemetry, and load/security testing.

## What “enterprise-ready” means here
This is a **serious reference scaffold**, not a claim of certified production readiness. The package
includes core architectural patterns and implementation seams; before real financial data is used,
complete the checklist in `docs/PRODUCTION_READINESS.md`, run integration tests against real services,
and get security/compliance sign-off. In particular, validate LangGraph checkpoint compatibility
with your pinned versions, run RLS tests under a non-owner DB role, and implement your organisation's
identity provider and data-retention rules.

## Optional integrations

- AWS adapters: `pip install -e '.[aws]'`
- Deep Agents + MCP server/client: `pip install -e '.[agentic]'`
- Test/lint tools: `pip install -e '.[dev]'`

Select Bedrock with `LLM_PROVIDER=bedrock` and `EMBEDDING_PROVIDER=bedrock`; grant the runtime IAM role access to the selected Bedrock models, S3 bucket, KMS key and Textract actions. The default pgvector embedding schema is 1536 dimensions and is paired with Titan Text Embeddings v1.

## Version 3.4.0 document and agent architecture upgrade

This revision adds tenant-scoped document identity/versioning, byte and normalized-content duplicate detection, child-chunk fingerprinting, parent-child chunk generation, deduplicated embedding-content storage separated from source provenance, multi-document ingestion orchestration, RLS-protected document/chunk tables, an optional Deep Agents execution adapter injected into LangGraph dispatch, an MCP tool server that obtains authority from authenticated request context, and AWS SDK retry/timeout configuration. See `docs/SCALABLE_DOCUMENT_AND_AGENT_ARCHITECTURE.md` for the complete flow and implementation boundaries. Apply `alembic upgrade head`.

## Version 3.1.0 reliability updates

This revision adds transactionally persisted outbox events, tenant-scoped idempotency keys, creator/reviewer separation of duties, centralized review transitions, tenant transaction context, bounded LangGraph rework, policy version metadata, hybrid retrieval, and audit read access. Apply migrations with `alembic upgrade head`. Run Celery Beat alongside the worker; the worker must consume both `reviews` and `outbox` queues. See `docs/PRODUCTION_READINESS.md` and `docs/KNOWN_LIMITATIONS.md` for deployment requirements and remaining validation work.


## Local Docker setup (3.1.0)

1. Copy `.env.example` to `.env` and `.env.runtime.example` to `.env.runtime`; set strong, matching database credentials and a long JWT secret. The application loads `.env.runtime` for local execution; Compose injects the same values into containers.
2. Run `docker compose up --build -d`. A one-shot `migrate` service applies Alembic migrations before the API, worker, and Beat services start.
3. The Compose stack includes PostgreSQL, Redis, the migration job, API, a Celery review/outbox worker, a separately scalable `document-worker` consuming the `documents` queue, and one Celery Beat publisher. The database init script creates a non-superuser `app_user` role; API and worker containers do not use the PostgreSQL administrator account.

For an existing PostgreSQL volume, read the migration and role-upgrade notes in `docs/PRODUCTION_READINESS.md` before starting the new application.

## Staff-level domain expansion

See `docs/STAFF_LEVEL_UPGRADE_BLUEPRINT.md` for the target financial-services architecture, prioritized capability roadmap, security/reliability decisions and acceptance criteria. See `docs/STAFF_LEVEL_INTERVIEW_STORY.md` for a truthful interview narrative and deep-dive answers. These documents distinguish current code from proposed capabilities; roadmap items are not represented as implemented features.

## Staff-level capability modules (revision 3.2.0)

This revision adds executable reference modules for adaptive task planning, document intake, evidence provenance, semantic claim evaluation, contradiction checks, deterministic portfolio stress scenarios, policy version impact candidates, least-privilege connector contracts, OIDC/JWKS verification and optional OpenTelemetry bootstrap. The adaptive planner is wired into the LangGraph planning node; the other modules are service components and are not falsely represented as end-to-end production integrations.

See [`docs/SEVEN_STAFF_CAPABILITIES_STATUS.md`](docs/SEVEN_STAFF_CAPABILITIES_STATUS.md) for an item-by-item implementation boundary, and [`docs/STAFF_LEVEL_UPGRADE_BLUEPRINT.md`](docs/STAFF_LEVEL_UPGRADE_BLUEPRINT.md) for target architecture. Run `pip install -e '.[dev]' && pytest -q`. Optional extras: `pip install -e '.[observability]'` and `pip install -e '.[performance]'`.


## AWS implementation profile (v3.3.0)

This revision adds optional AWS adapters for S3 source-document storage, asynchronous Textract OCR for scanned PDFs, Amazon Bedrock embeddings, and Bedrock Converse chat-model inference. The local Docker profile remains supported. See [`docs/aws/AWS_IMPLEMENTATION.md`](docs/aws/AWS_IMPLEMENTATION.md) for configuration, IAM, Terraform, upload API usage, architecture boundaries and production checklist.

Install AWS extras with `pip install -e '.[aws]'`. Configure `LLM_PROVIDER=bedrock` and/or `EMBEDDING_PROVIDER=bedrock` to select Bedrock. The current pgvector schema is fixed at 1536 dimensions; the Bedrock embedding default is Titan Text Embeddings v1 to match it.


## Version 3.4.1 — multimodal ingestion and observability

This update adds segment-aware extraction for TXT/HTML/PDF/images/video, PDF table detection,
embedded-image OCR, Textract OCR injection, video audio transcription and sampled-frame OCR.
Policy uploads now use segment-aware chunks with modality/page/timestamp provenance labels.
It also adds JSON request logging, per-stage ingestion logs, LangGraph node instrumentation,
Deep Agent/MCP task logs, Celery worker observability and optional OpenTelemetry trace export.

Install optional components with `pip install -e '.[aws,multimodal,observability]'`.
Read `docs/MULTIMODAL_INGESTION_AND_LOGGING.md` for system dependencies, configuration,
capability boundaries and production limitations.


## Version 3.4.2 — vision, temporal video understanding and hierarchical retrieval

This update adds OpenAI- or Bedrock-backed visual interpretation for charts/diagrams and
chronologically grouped video-frame analysis (sampling behaviour superseded by v3.4.3 exhaustive mode); row-aware table chunking; durable source-version
identity; PostgreSQL parent/child persistence; tenant-scoped deduplicated embeddings; page and
video timestamp provenance; and actual `ParentChildVectorRetriever` wiring in the LangGraph
retrieval loader. Apply migration `0006_multimodal_provenance` with `alembic upgrade head`.
See [`docs/MULTIMODAL_INGESTION_AND_LOGGING.md`](docs/MULTIMODAL_INGESTION_AND_LOGGING.md).

## Version 3.4.3 — asynchronous ingestion and exhaustive video analysis

The upload endpoint now returns `202 Accepted` after S3 storage and a transactionally persisted ingestion job/outbox event. A separate `document-worker` Celery service consumes the `documents` queue and performs parsing, OCR, vision, video transcription, chunking, embedding and PostgreSQL parent/child persistence. Poll `GET /v1/documents/ingestions/{job_id}` for status and results. Migration `0007_async_document_jobs` adds the tenant-RLS-protected job table.

Video defaults to `VIDEO_FRAME_MODE=all`: every decoded frame is sent to the vision model in chronological batches, with batch timestamp provenance and a map-reduced full-timeline summary. `MAX_VIDEO_FRAMES` is a fail-closed ceiling; `VIDEO_FRAME_MODE=interval` is an explicit non-exhaustive mode. See [`docs/ASYNC_MULTIMODAL_INGESTION_3_4_3.md`](docs/ASYNC_MULTIMODAL_INGESTION_3_4_3.md) for the architecture, configuration, cost implications, and generated-fixture E2E test.
