# Current Features

This page summarizes what ai-memory-hub can do today. Detailed design notes and
implementation plans are linked from the navigation, but this page is the quick
inventory for GitHub Pages readers.

## Runtime Surfaces

| Area | Available now | Where to start |
| --- | --- | --- |
| Public HTTP API | `POST /memory/save` and `POST /memory/ask`, plus health, readiness, observability, and OAuth infrastructure. | [Technical overview](overview.md) |
| MCP server | Exactly `memory_save` and `memory_ask`; no public MCP resources, prompts, or legacy tool profile. | [Agent integration](agents.md) |
| Operator workflows | Connect UI and CLI imports, review, project administration, and diagnostic reads under `/operator/memory/*`. | [Import conversations](importing_conversations.md) |
| CLI | `aim ingest`, `aim search`, `aim retrieve`, `aim ask`, `aim serve`, `aim health`, config inspection, and storage checks. | [Technical overview](overview.md#cli) |
| Containers | Non-root container image, readiness and liveness checks, and provider-specific compose examples. | [Storage provider examples](storage_provider_examples.md) |
| Docs site | GitHub Pages build through MkDocs Material. | [Documentation and planning](plans.md) |

## Memory Capabilities

- Schema-validated conversation ingestion through public save operations and
  explicit operator/CLI import entrypoints.
- Deterministic normalization, message chunking, deduplication, and content hash
  handling.
- Append-only accepted memory history for `v1.0.0-beta`; destructive memory
  update/delete endpoints and MCP tools are not part of the beta surface.
- Semantic search and exact retrieval remain internal strategies selected by
  `memory_ask` rather than separate public operations.
- Question answering over retrieved memories with bounded citations,
  confidence, interpreted scope, and provenance-oriented metadata.
- Profile and project fact extraction paths for direct recall.
- Sensitive-content quarantine for likely secrets and high-confidence PII before
  default recall, fact extraction, profile reads, or vector indexing.
- Conversation-aware grouping and retrieval precision improvements.
- Unicode text storage and multilingual retrieval when the configured embedding
  model supports the stored and queried languages.

## Storage And Embeddings

ai-memory-hub uses one metadata provider and one vector provider at runtime.
SQLite plus LanceDB is the easiest local path, while larger or shared setups can
switch providers through configuration.

| Provider type | Available providers |
| --- | --- |
| Metadata | SQLite, Postgres, MongoDB |
| Vector | LanceDB, Qdrant, Milvus, Weaviate, PGVector, MongoDB Atlas Vector Search, Elasticsearch, OpenSearch, Redis/RediSearch, Pinecone, Turbopuffer, Vespa, Typesense, in-memory |
| Embeddings | Deterministic local embeddings for smoke tests and HTTP embedding endpoints for useful semantic retrieval |

Provider startup checks cover schema compatibility, vector dimensions, selected
distance modes, fallback behavior, health state, and secret redaction.

## Security And Privacy

- Auth modes are `none` for CI/maintainer loopback smoke tests,
  `bearer_token` for personal-token compatibility, and
  `oauth_resource_server` for the hub-issued MCP OAuth flow, plus
  `oidc_resource_server` for external OIDC discovery/JWKS validation.
- Bearer-token authentication protects `/memory/*` and `/mcp/*` when auth is
  enabled.
- Public `/health`, `/ready`, `/observability`, OAuth protected-resource
  metadata, authorization-server metadata, and Connect/OAuth browser routes.
- Google is the currently supported Connect UI passport provider. Meta and X
  remain disabled placeholders until their provider flows and tests ship.
- Secret redaction for DSNs, API keys, and sensitive provider configuration.
- Conservative telemetry defaults: no payloads, message text, embeddings, raw
  tool arguments, or query text in logs by default.
- `observability.debug_payloads` remains false by default for privacy.
- Runtime health and diagnostics avoid exposing credentials.

## Shipped HTTP Surface

- `POST /memory/save`
- `POST /memory/ask`
- `GET /health`
- `GET /ready`
- `GET /observability`
- `GET /.well-known/oauth-protected-resource`
- `GET /.well-known/oauth-protected-resource/mcp`
- `GET /.well-known/oauth-authorization-server`
- Connect UI and local OAuth routes under `/connect`, `/auth/*`, and `/oauth/*`

## Shipped MCP Tool Surface

- `memory_save`
- `memory_ask`

## Observability

The service now has a practical local observability baseline:

- Structured text or JSON logs with request IDs, trace IDs, span IDs, operation
  names, and provider context where available.
- HTTP request-id middleware.
- `/health`, `/ready`, and `/observability` endpoints.
- Optional OpenTelemetry tracing for FastAPI, HTTP clients, and PostgreSQL DB-API calls.
- Metrics for API/MCP outcomes, latency, health, vector rows, provider failures,
  and fallback state.
- A local observability compose example with OpenTelemetry Collector, Jaeger,
  Prometheus, and Grafana-compatible metrics flow.

See [Observability](observability.md) for setup and operator notes.

## Integration And Testing

- Bruno integration smoke coverage for health, HTTP memory flow, and MCP memory
  flow.
- Provider live-check workflows for common local and hosted-adjacent storage
  backends.
- Unit, integration, and end-to-end test layout in the repository.
- Release readiness, container, docs publishing, and governance checklists.
