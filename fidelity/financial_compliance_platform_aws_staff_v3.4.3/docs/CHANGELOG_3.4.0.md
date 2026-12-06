# 3.4.0 — Document lifecycle, hierarchical retrieval and agent execution

## Added
- Tenant-scoped document identity primitives for raw bytes and normalized extracted text.
- Logical document versioning and alias/provenance linking for duplicate content uploaded under another logical ID.
- Stable child chunk fingerprints and separate chunk-content versus source-occurrence records.
- Parent-child chunker with deterministic IDs, character offsets and parent expansion.
- Multi-document batch ingestion coordinator with per-document outcomes and idempotent duplicate handling.
- PostgreSQL models and migration `0005_document_hierarchy`, including tenant RLS and HNSW vector index for deduplicated embeddings.
- Parent-child vector retrieval adapter with tenant and optional document ACL predicates applied before ranking.
- Optional Deep Agents execution adapter injected at LangGraph dispatch.
- MCP policy-search server that reads principal authority from trusted request context.
- Shared OpenAI/Bedrock chat model factory and Bedrock SDK retry/timeout/pool configuration.

## Validation
- `python -m compileall app tests`
- `pytest -q`: 28 passed in the local validation environment.

## Not represented as completed cloud provisioning
Production rollout still requires a concrete durable ingestion sink/repository, upload API composition, authenticated MCP context propagation, IAM/network/secrets setup, real AWS integration tests, database migration execution, and RLS tests against the actual non-owner runtime role. The in-memory identity registry is a testable reference implementation; PostgreSQL uniqueness/locking must be used for cross-worker race safety in production.
