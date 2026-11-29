from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import jsonschema
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field

from memory.api.connect_ui import connect_status, register_connect_routes
from memory.api.import_service import (
    ImportRequestError,
    PreparedImport,
    import_openapi_request_body,
    prepare_import_request,
)
from memory.auth import (
    AUTH_ERROR_CODE_HEADER,
    AUTH_MISSING_SCOPES_HEADER,
    AUTH_REQUIRED_SCOPES_HEADER,
    authorization_server_metadata,
    install_auth_middleware,
    protected_resource_metadata,
)
from memory.backend.log_safety import install_secret_redaction_filter, redact_secrets
from memory.backend.redaction import redact_content_hashes
from memory.config import HubConfig, ensure_token_hash_secret, normalize_config
from memory.import_outcomes import (
    conflict_receipt,
    import_counts,
    ingestion_receipt,
    is_conflict_error,
    is_retryable_conflict,
)
from memory.ingestion.base_agent import BaseIngestionAgent
from memory.ingestion.mvp_ingestion import reset_audit_context, set_audit_context
from memory.ingestion.mvp_ingestion_agent import MVPIngestionAgent
from memory.ingestion.save_intent import (
    InsertDisposition,
    SaveIntentError,
    validate_insert_save_intent,
)
from memory.ingestion.save_receipt import save_receipt
from memory.ingestion.thread_models import SearchResultMode
from memory.interfaces.mcp_server import create_mcp_server
from memory.observability.logging import configure_logging
from memory.observability.metrics import (
    MetricsStatus,
    configure_metrics,
    metrics,
    record_health_metrics,
)
from memory.observability.tracing import TracingStatus, configure_tracing

logger = logging.getLogger(__name__)
REQUEST_ID_HEADER = "x-request-id"
RAW_CAPTURE_ARTIFACT_KEYS = frozenset(
    {
        "raw_html",
        "html_snapshot",
        "dom_snapshot",
        "screenshot",
        "screenshot_data",
        "selector_evidence",
    }
)


class SearchRequest(BaseModel):
    query: str
    top_k: int = Field(default=5, ge=1, le=100)
    result_mode: str = SearchResultMode.CHUNKS.value
    project_id: str | None = None
    memory_status: str = "active"
    source: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    tags: list[str] | None = None
    thread_id: str | None = None
    handoff_only: bool = False
    source_client: str | None = None
    source_session_id: str | None = None
    include_query_plan: bool = False


class RetrieveRequest(BaseModel):
    id: str
    project_id: str | None = None
    memory_status: str = "active"


class AskRequest(BaseModel):
    question: str
    top_k: int = Field(default=5, ge=1, le=100)
    max_context_tokens: int | None = Field(default=None, ge=1)
    result_mode: str = SearchResultMode.CHUNKS.value
    project_id: str | None = None
    memory_status: str = "active"
    source: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    tags: list[str] | None = None
    thread_id: str | None = None
    handoff_only: bool = False
    source_client: str | None = None
    source_session_id: str | None = None
    include_query_plan: bool = False


class InsertRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str | None = None
    source: str | None = None
    timestamp: str | None = None
    title: str | None = None
    messages: list[dict[str, Any]] | None = None
    metadata: dict[str, Any] | None = None
    project_id: str | None = None


class FactSearchRequest(BaseModel):
    query: str | None = None
    subject: str | None = None
    predicate: str | None = None
    include_superseded: bool = False
    project_id: str | None = None
    source: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    confidence: str | None = None
    status: str | None = None
    source_quality: str | None = None
    save_intent: str | None = None
    save_intent_source: str | None = None
    freshness_from: str | None = None
    freshness_to: str | None = None


class ProfileGetRequest(BaseModel):
    subject: str = "user"
    project_id: str | None = None
    source: str | None = None
    predicate: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    confidence: str | None = None
    status: str | None = None
    source_quality: str | None = None
    save_intent: str | None = None
    save_intent_source: str | None = None
    freshness_from: str | None = None
    freshness_to: str | None = None


class FactSupersedeRequest(BaseModel):
    fact_id: str
    superseded_by: str
    project_id: str | None = None


class MemoryReviewRequest(BaseModel):
    id: str
    project_id: str | None = None


def _register_health_routes(
    app: FastAPI, agent: BaseIngestionAgent, config: HubConfig
) -> None:
    async def health() -> dict[str, Any]:
        health_state = redact_content_hashes(await agent.health())
        record_health_metrics(health_state)
        return {
            "status": "ok",
            "health": health_state,
        }

    async def ready() -> dict[str, Any]:
        health_state = redact_content_hashes(await agent.health())
        record_health_metrics(health_state)
        connect_ui = connect_status(config)
        external_oidc = getattr(app.state, "external_oidc_validator", None)
        if external_oidc is not None:
            external_oidc_status = connect_ui.get("external_oidc")
            if isinstance(external_oidc_status, dict):
                external_oidc_status.update(await external_oidc.readiness())
        embedding_health = health_state.get("embedding_health")
        embedding_provider = None
        if isinstance(embedding_health, dict):
            embedding_provider = embedding_health.get("provider")
        if embedding_provider is None and isinstance(health_state.get("embedding"), dict):
            embedding_provider = health_state["embedding"].get("provider")
        return {
            "status": "ok",
            "mode": health_state.get("mode"),
            "metadata_provider": health_state.get("metadata_provider"),
            "vector_provider": health_state.get("vector_provider"),
            "embedding_provider": embedding_provider,
            "telemetry_enabled": _telemetry_enabled(app),
            "connect_ui": connect_ui,
            "health": health_state,
        }

    async def observability() -> dict[str, Any]:
        health_state = redact_content_hashes(await agent.health())
        record_health_metrics(health_state)
        return {
            "status": "ok",
            "runtime": {
                "mode": health_state.get("mode"),
                "metadata_provider": health_state.get("metadata_provider"),
                "vector_provider": health_state.get("vector_provider"),
                "requested_vector_provider": health_state.get(
                    "requested_vector_provider"
                ),
                "embedding": health_state.get("embedding"),
                "embedding_health": health_state.get("embedding_health"),
                "tokenizer": {
                    "enabled": config.tokenizer.enabled,
                    "encoding": config.tokenizer.encoding,
                },
                "interfaces": {
                    "api": config.interfaces.api,
                    "mcp": config.interfaces.mcp,
                },
                "auth_mode": config.api.auth,
                "connect_ui": connect_status(config),
                "storage": {
                    "profile": config.storage.profile,
                    "dry_run": config.storage.dry_run,
                    "vector_fallback_allowed": config.storage.vector.allow_fallback,
                },
            },
            "observability": {
                "logging": {
                    "enabled": config.observability.logging.enabled,
                    "format": config.observability.logging.format,
                    "level": config.observability.logging.level,
                    "access_logs": config.observability.logging.access_logs,
                    "request_id_header": config.observability.logging.request_id_header,
                    "include_stack_traces": (
                        config.observability.logging.include_stack_traces
                    ),
                },
                "debug_payloads": config.observability.debug_payloads,
                "embedding_readiness_probe": (
                    config.observability.embedding_readiness_probe
                ),
                "tracing": _tracing_status(app).as_dict(),
                "metrics": _metrics_status(app).as_dict(),
                "telemetry_enabled": _telemetry_enabled(app),
            },
        }

    app.get("/health")(health)
    app.get("/ready")(ready)
    app.get("/observability")(observability)


def _tracing_status(app: FastAPI) -> TracingStatus:
    status = getattr(app.state, "tracing_status", None)
    if isinstance(status, TracingStatus):
        return status
    return TracingStatus(enabled=False, configured=False)


def _metrics_status(app: FastAPI) -> MetricsStatus:
    status = getattr(app.state, "metrics_status", None)
    if isinstance(status, MetricsStatus):
        return status
    return MetricsStatus(enabled=False, configured=False)


def _telemetry_enabled(app: FastAPI) -> bool:
    return _tracing_status(app).enabled or _metrics_status(app).enabled


def _register_protected_resource_metadata_routes(app: FastAPI, config: HubConfig) -> None:
    async def root_metadata() -> dict[str, object]:
        return protected_resource_metadata(config, resource_path="/mcp")

    async def mcp_metadata() -> dict[str, object]:
        return protected_resource_metadata(config, resource_path="/mcp")

    app.get("/.well-known/oauth-protected-resource")(root_metadata)
    app.get("/.well-known/oauth-protected-resource/mcp")(mcp_metadata)


def _register_authorization_server_metadata_routes(app: FastAPI, config: HubConfig) -> None:
    async def metadata() -> dict[str, object]:
        return authorization_server_metadata(config)

    app.get("/.well-known/oauth-authorization-server")(metadata)


def _register_request_failure_logging(app: FastAPI, config: HubConfig) -> None:
    request_id_header = config.observability.logging.request_id_header

    @app.middleware("http")
    async def log_request_failures(request: Request, call_next: Any) -> Any:
        request_id = _request_id(request, header_name=request_id_header)
        request.state.request_id = request_id
        audit_token = set_audit_context(source_surface="http", request_id=request_id)
        started = time.perf_counter()
        route = request.url.path
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - started) * 1000
            metrics.increment(
                "memory_api_requests_total",
                route=route,
                status_code=500,
            )
            metrics.observe(
                "memory_api_request_duration_ms",
                elapsed_ms,
                route=route,
                status_code=500,
            )
            logger.exception(
                "memory request failed",
                extra={
                    "event": "http_request_failed",
                    "method": request.method,
                    "path": request.url.path,
                    "auth_mode": config.api.auth,
                    "status_code": 500,
                    "request_id": request_id,
                },
            )
            raise
        finally:
            reset_audit_context(audit_token)
        elapsed_ms = (time.perf_counter() - started) * 1000
        metrics.increment(
            "memory_api_requests_total",
            route=route,
            status_code=response.status_code,
        )
        metrics.observe(
            "memory_api_request_duration_ms",
            elapsed_ms,
            route=route,
            status_code=response.status_code,
        )
        response.headers[request_id_header] = request_id
        if response.status_code >= 400:
            log_extra = {
                "event": "http_request_error",
                "method": request.method,
                "path": request.url.path,
                "auth_mode": config.api.auth,
                "status_code": response.status_code,
                "request_id": request_id,
            }
            auth_error_code = response.headers.get(AUTH_ERROR_CODE_HEADER)
            if auth_error_code:
                log_extra["error_code"] = auth_error_code
            required_scopes = response.headers.get(AUTH_REQUIRED_SCOPES_HEADER)
            if required_scopes:
                log_extra["required_scopes"] = required_scopes
            missing_scopes = response.headers.get(AUTH_MISSING_SCOPES_HEADER)
            if missing_scopes:
                log_extra["missing_scopes"] = missing_scopes
            logger.info(
                "memory request returned error",
                extra=log_extra,
            )
        _normalize_public_redirect_location(request, response, config)
        return response


def _configure_cors(app: FastAPI, config: HubConfig) -> None:
    if not config.api.cors_allow_origins:
        return
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.api.cors_allow_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            config.observability.logging.request_id_header,
        ],
        expose_headers=[
            "WWW-Authenticate",
            AUTH_ERROR_CODE_HEADER,
            AUTH_REQUIRED_SCOPES_HEADER,
            AUTH_MISSING_SCOPES_HEADER,
            config.observability.logging.request_id_header,
        ],
    )


def _normalize_public_redirect_location(
    request: Request, response: Any, config: HubConfig
) -> None:
    if response.status_code < 300 or response.status_code >= 400:
        return
    public_base_url = config.api.public_base_url.rstrip("/")
    if not public_base_url:
        return
    location = response.headers.get("location")
    if not location:
        return
    public = urlparse(public_base_url)
    target = urlparse(location)
    if not target.scheme or not target.netloc:
        return
    if target.hostname != public.hostname:
        return
    request_port = request.url.port
    public_port = public.port
    target_port = target.port
    same_request_port = target_port == request_port
    same_public_port = target_port == public_port
    default_public_port = target_port is None and public_port is None
    if not (same_request_port or same_public_port or default_public_port):
        return
    response.headers["location"] = urlunparse(
        (
            public.scheme,
            public.netloc,
            target.path,
            target.params,
            target.query,
            target.fragment,
        )
    )


def _request_id(request: Request, *, header_name: str = REQUEST_ID_HEADER) -> str:
    value = request.headers.get(header_name, "").strip()
    if value and "\r" not in value and "\n" not in value and len(value) <= 128:
        return value
    return str(uuid4())


def _register_api_routes(
    app: FastAPI, agent: BaseIngestionAgent, config: HubConfig
) -> None:
    def owner_id(request: Request) -> str | None:
        auth = getattr(request.state, "auth", None)
        return getattr(auth, "owner_id", None)

    def provider_failure(operation: str, error_code: str, exc: Exception) -> HTTPException:
        logger.exception(
            "memory operation failed",
            extra={
                "event": "memory_operation_failed",
                "operation": operation,
                "error_code": error_code,
            },
        )
        return HTTPException(
            status_code=503,
            detail={
                "error_code": error_code,
                "error_message": redact_secrets(str(exc)),
            },
        )

    def prepare_insert_payload(
        conversation_payload: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None, InsertDisposition]:
        _reject_raw_capture_artifacts(conversation_payload)
        project_id = _pop_insert_project_id(conversation_payload)
        metadata = conversation_payload.get("metadata")
        if isinstance(metadata, dict):
            value = metadata.get("project_id")
            project_id = str(value) if value is not None else project_id
        disposition = validate_insert_save_intent(
            conversation_payload,
            insert_policy=config.memory.insert_policy,
        )
        return conversation_payload, project_id, disposition

    async def execute_insert(
        prepared: tuple[dict[str, Any], str | None, InsertDisposition],
        request: Request,
    ) -> dict[str, Any]:
        conversation_payload, project_id, disposition = prepared
        if disposition == InsertDisposition.PENDING_REVIEW:
            result = redact_content_hashes(
                await agent.store_pending_review_memory(
                    conversation_payload,
                    owner_id=owner_id(request),
                    project_id=project_id,
                )
            )
        else:
            result = redact_content_hashes(
                await agent.ingest_messages(
                    conversation_payload,
                    owner_id=owner_id(request),
                    project_id=project_id,
                )
            )
        metrics.increment(
            "memory_insert_total",
            source=conversation_payload.get("source") or "unknown",
            status=result.get("status") or "ok",
            deduplicated=result.get("deduplicated", False),
        )
        return result

    async def save_request(
        conversation_json: InsertRequest,
        request: Request,
        *,
        operation: str,
        compact_receipt: bool,
    ) -> dict[str, Any]:
        def validation_detail(message: str) -> str | dict[str, str]:
            if not compact_receipt:
                return message
            return {"error_code": "invalid_input", "error_message": message}

        try:
            conversation_payload = conversation_json.model_dump(exclude_none=True)
            result = await execute_insert(
                prepare_insert_payload(conversation_payload), request
            )
            return save_receipt(result) if compact_receipt else result
        except jsonschema.ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=validation_detail(exc.message)
            ) from exc
        except SaveIntentError as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "error_code": exc.error_code,
                    "error_message": str(exc),
                },
            ) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            status_code = 409 if str(exc).startswith("concurrent_append_conflict") else 400
            raise HTTPException(
                status_code=status_code, detail=validation_detail(str(exc))
            ) from exc
        except Exception as exc:
            raise provider_failure(operation, f"{operation}_failed", exc) from exc

    async def memory_insert(
        conversation_json: InsertRequest, request: Request
    ) -> dict[str, Any]:
        return await save_request(
            conversation_json,
            request,
            operation="insert",
            compact_receipt=False,
        )

    async def memory_save(
        conversation_json: InsertRequest, request: Request
    ) -> dict[str, Any]:
        return await save_request(
            conversation_json,
            request,
            operation="save",
            compact_receipt=True,
        )

    app.post("/memory/save")(memory_save)

    async def memory_import(request: Request) -> dict[str, Any]:
        try:
            imported = await prepare_import_request(request)
            prepared_payloads = [
                prepare_insert_payload(payload) for payload in imported.payloads
            ]
            for payload, project_id, _disposition in prepared_payloads:
                await agent.validate_messages(
                    payload,
                    owner_id=owner_id(request),
                    project_id=project_id,
                )
            results: list[dict[str, Any]] = []
            for index, prepared in enumerate(prepared_payloads):
                try:
                    result = await execute_insert(prepared, request)
                except ValueError as exc:
                    if is_conflict_error(exc):
                        results.append(
                            conflict_receipt(
                                index, retryable=is_retryable_conflict(exc)
                            )
                        )
                        continue
                    if not results:
                        raise
                    results.append(
                        _record_partial_import_failure(imported.parser, index, exc)
                    )
                    return _import_response(imported, results, status="partial")
                except Exception as exc:
                    if not results:
                        raise
                    results.append(
                        _record_partial_import_failure(imported.parser, index, exc)
                    )
                    return _import_response(imported, results, status="partial")
                results.append(_import_receipt(index, result))
            status = (
                "partial"
                if any(result["status"] in {"conflict", "error"} for result in results)
                else "ok"
            )
            return _import_response(imported, results, status=status)
        except ImportRequestError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except jsonschema.ValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail="imported conversation failed canonical validation",
            ) from exc
        except SaveIntentError as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "error_code": exc.error_code,
                    "error_message": str(exc),
                },
            ) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="imported conversation failed validation",
            ) from exc
        except Exception as exc:
            raise provider_failure("import", "import_failed", exc) from exc

    app.post(
        "/operator/memory/import",
        summary="Import an external conversation export",
        description=(
            "Upload UTF-8 export bytes and explicitly select a registered parser. "
            "Filenames and media types are never used to infer the parser."
        ),
        openapi_extra=import_openapi_request_body(),
    )(memory_import)

    async def memory_search(payload: SearchRequest, request: Request) -> dict[str, Any]:
        try:
            return redact_content_hashes(
                await agent.search(
                    payload.query,
                    top_k=payload.top_k,
                    result_mode=payload.result_mode,
                    owner_id=owner_id(request),
                    project_id=payload.project_id,
                    memory_status=payload.memory_status,
                    source=payload.source,
                    date_from=payload.date_from,
                    date_to=payload.date_to,
                    tags=payload.tags,
                    thread_id=payload.thread_id,
                    handoff_only=payload.handoff_only,
                    source_client=payload.source_client,
                    source_session_id=payload.source_session_id,
                    include_query_plan=payload.include_query_plan,
                )
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise provider_failure("search", "search_failed", exc) from exc

    app.post("/operator/memory/search")(memory_search)

    async def memory_retrieve(payload: RetrieveRequest, request: Request) -> dict[str, Any]:
        try:
            conversation = await agent.retrieve(
                payload.id,
                owner_id=owner_id(request),
                project_id=payload.project_id,
                memory_status=payload.memory_status,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if conversation is None:
            raise HTTPException(status_code=404, detail="memory not found")
        return {"status": "ok", "memory": redact_content_hashes(conversation)}

    app.post("/operator/memory/retrieve")(memory_retrieve)

    async def memory_ask(payload: AskRequest, request: Request) -> dict[str, Any]:
        try:
            return redact_content_hashes(
                await agent.ask(
                    payload.question,
                    top_k=payload.top_k,
                    max_context_tokens=payload.max_context_tokens,
                    result_mode=payload.result_mode,
                    owner_id=owner_id(request),
                    project_id=payload.project_id,
                    memory_status=payload.memory_status,
                    source=payload.source,
                    date_from=payload.date_from,
                    date_to=payload.date_to,
                    tags=payload.tags,
                    thread_id=payload.thread_id,
                    handoff_only=payload.handoff_only,
                    source_client=payload.source_client,
                    source_session_id=payload.source_session_id,
                    include_query_plan=payload.include_query_plan,
                )
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise provider_failure("ask", "ask_failed", exc) from exc

    app.post("/memory/ask")(memory_ask)

    async def memory_fact_search(
        payload: FactSearchRequest, request: Request
    ) -> dict[str, Any]:
        try:
            return redact_content_hashes(
                await agent.fact_search(
                    query=payload.query,
                    subject=payload.subject,
                    predicate=payload.predicate,
                    include_superseded=payload.include_superseded,
                    owner_id=owner_id(request),
                    project_id=payload.project_id,
                    source=payload.source,
                    date_from=payload.date_from,
                    date_to=payload.date_to,
                    confidence=payload.confidence,
                    status=payload.status,
                    source_quality=payload.source_quality,
                    save_intent=payload.save_intent,
                    save_intent_source=payload.save_intent_source,
                    freshness_from=payload.freshness_from,
                    freshness_to=payload.freshness_to,
                )
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    app.post("/operator/memory/facts/search")(memory_fact_search)

    async def memory_profile_get(
        payload: ProfileGetRequest, request: Request
    ) -> dict[str, Any]:
        try:
            return redact_content_hashes(
                await agent.profile_get(
                    subject=payload.subject,
                    owner_id=owner_id(request),
                    project_id=payload.project_id,
                    source=payload.source,
                    predicate=payload.predicate,
                    date_from=payload.date_from,
                    date_to=payload.date_to,
                    confidence=payload.confidence,
                    status=payload.status,
                    source_quality=payload.source_quality,
                    save_intent=payload.save_intent,
                    save_intent_source=payload.save_intent_source,
                    freshness_from=payload.freshness_from,
                    freshness_to=payload.freshness_to,
                )
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    app.post("/operator/memory/profile/get")(memory_profile_get)

    async def memory_fact_supersede(
        payload: FactSupersedeRequest, request: Request
    ) -> dict[str, Any]:
        try:
            return redact_content_hashes(
                await agent.fact_supersede(
                    fact_id=payload.fact_id,
                    superseded_by=payload.superseded_by,
                    owner_id=owner_id(request),
                    project_id=payload.project_id,
                )
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    app.post("/operator/memory/facts/supersede")(memory_fact_supersede)

    async def memory_pending_approve(
        payload: MemoryReviewRequest, request: Request
    ) -> dict[str, Any]:
        try:
            return redact_content_hashes(
                await agent.approve_pending_memory(
                    payload.id,
                    owner_id=owner_id(request),
                    project_id=payload.project_id,
                )
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def memory_pending_reject(
        payload: MemoryReviewRequest, request: Request
    ) -> dict[str, Any]:
        try:
            return redact_content_hashes(
                await agent.reject_pending_memory(
                    payload.id,
                    owner_id=owner_id(request),
                    project_id=payload.project_id,
                )
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    app.post("/operator/memory/pending/approve")(memory_pending_approve)
    app.post("/operator/memory/pending/reject")(memory_pending_reject)

    async def memory_project_list(request: Request) -> dict[str, Any]:
        try:
            return redact_content_hashes(await agent.project_list(owner_id=owner_id(request)))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def memory_project_default_get(request: Request) -> dict[str, Any]:
        try:
            return redact_content_hashes(
                await agent.project_default_get(owner_id=owner_id(request))
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def memory_project_get(project_id: str, request: Request) -> dict[str, Any]:
        try:
            result = await agent.project_get(project_id, owner_id=owner_id(request))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail="project not found")
        return redact_content_hashes(result)

    app.get("/operator/memory/projects")(memory_project_list)
    app.get("/operator/memory/projects/default")(memory_project_default_get)
    app.get("/operator/memory/projects/{project_id}")(memory_project_get)


def _pop_insert_project_id(conversation_json: dict[str, Any]) -> str | None:
    value = conversation_json.pop("project_id", None)
    if value is None:
        return None
    metadata = conversation_json.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        conversation_json["metadata"] = metadata
    metadata["project_id"] = str(value)
    return str(value)


def _import_receipt(index: int, result: dict[str, Any]) -> dict[str, Any]:
    return ingestion_receipt(index, result)


def _import_error_receipt(index: int, exc: Exception) -> dict[str, Any]:
    if isinstance(exc, PermissionError):
        error_code = "permission_denied"
    elif isinstance(exc, (ValueError, jsonschema.ValidationError, SaveIntentError)):
        error_code = "validation_failed"
    else:
        error_code = "insert_failed"
    return {"index": index, "status": "error", "error_code": error_code}


def _record_partial_import_failure(
    parser: str, index: int, exc: Exception
) -> dict[str, Any]:
    logger.exception(
        "multipart import stopped after an insertion failure",
        extra={
            "event": "memory_import_partial_failure",
            "parser": parser,
            "failed_index": index,
        },
    )
    return _import_error_receipt(index, exc)


def _import_response(
    imported: PreparedImport,
    results: list[dict[str, Any]],
    *,
    status: str,
) -> dict[str, Any]:
    response: dict[str, Any] = {
        "status": status,
        "parser": imported.parser,
        "schema_applied": imported.schema_applied,
        "conversation_count": len(imported.payloads),
        "results": results,
    }
    response.update(import_counts(results))
    if imported.schema_version is not None:
        response["schema_version"] = imported.schema_version
    if imported.schema_fingerprint is not None:
        response["schema_fingerprint"] = imported.schema_fingerprint
    return response


def _reject_raw_capture_artifacts(payload: dict[str, Any]) -> None:
    found = _raw_capture_artifact_paths(payload)
    if found:
        raise ValueError(
            "raw browser capture artifacts are not accepted by memory save endpoints: "
            + ", ".join(found)
        )


def _raw_capture_artifact_paths(value: Any, *, path: str = "$") -> list[str]:
    if isinstance(value, dict):
        found: list[str] = []
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if str(key) in RAW_CAPTURE_ARTIFACT_KEYS:
                found.append(child_path)
                continue
            found.extend(_raw_capture_artifact_paths(child, path=child_path))
        return found
    if isinstance(value, list):
        found = []
        for index, child in enumerate(value):
            found.extend(_raw_capture_artifact_paths(child, path=f"{path}[{index}]"))
        return found
    return []


def create_app(
    *,
    config: HubConfig | dict[str, Any] | None = None,
    ingestion_agent: BaseIngestionAgent | None = None,
) -> FastAPI:
    install_secret_redaction_filter()
    cfg = normalize_config(config)
    configure_logging(cfg.observability.logging)
    ensure_token_hash_secret(cfg)
    mcp_app = None
    agent = ingestion_agent or MVPIngestionAgent(
        config=cfg
    )

    # ⭐ Only enable MCP if config says so
    if cfg.interfaces.mcp:
        mcp = create_mcp_server(config=cfg, agent=agent)
        mcp_app = mcp.http_app(path="/")

    app = FastAPI(
        title="ai-memory-hub",
        version="0.1.0",
        lifespan=mcp_app.lifespan if mcp_app is not None else None,
    )
    app.state.tracing_status = configure_tracing(cfg.observability.tracing, app=app)
    app.state.metrics_status = configure_metrics(cfg.observability.metrics)

    register_connect_routes(app, agent=agent, config=cfg)
    install_auth_middleware(app, config=cfg, agent=agent)
    _register_request_failure_logging(app, cfg)
    _configure_cors(app, cfg)

    if mcp_app is not None:
        app.mount("/mcp", mcp_app)

    _register_health_routes(app, agent, cfg)
    _register_protected_resource_metadata_routes(app, cfg)
    _register_authorization_server_metadata_routes(app, cfg)

    # ⭐ Only enable API if config says so
    if cfg.interfaces.api:
        _register_api_routes(app, agent, cfg)

    print(
        "\n"
        + "==============================\n"
        + "  ai-memory-hub  |  RUNNING  \n"
        + "==============================\n"
        + f"  version: {app.version}\n"
        + f"  embeddings: {cfg.providers.embeddings}\n"
        + f"  embedding_model: {cfg.providers.embedding_model}\n"
        + f"  vector_db: {cfg.providers.vector_db}\n"
        + f"  mcp enabled: {cfg.interfaces.mcp}\n"
        + f"  api enabled: {cfg.interfaces.api}\n"
        + f"  data_dir: {cfg.paths.data_dir}\n"
    )

    return app
